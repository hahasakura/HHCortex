"""Verifies group notification card click permissions, clarification cards and group-chat pushes; all HTTP calls go through httpx.MockTransport."""

from __future__ import annotations

import datetime as dt
import json

import httpx

from hhcortex import locale, repo
from hhcortex.botinteraction import Service, feishu_card_event, feishu_card_json
from hhcortex.botinteraction.channel import (
    ChannelDingTalk,
    ChannelFeishu,
    Credential,
    Delivered,
    InboundEvent,
    OutboundMessage,
    ReplyRoute,
)
from hhcortex.botinteraction.channel_dingtalk import (
    forget_dingtalk_token,
    new_dingtalk_channel,
)
from hhcortex.botinteraction.channel_feishu import new_feishu_channel
from hhcortex.botinteraction.clarify_card import (
    ActionClarifyPost,
    ClarifyActionNext,
    ClarifyActionNo,
    ClarifyActionSave,
    ClarifyActionSaveStart,
    ClarifyActionYes,
    ClarifyPostConclusion,
    clarify_post_card,
)
from hhcortex.domain.constants import (
    BotChannelFeishu,
    BotClarifyAsking,
    BotClarifyConcluded,
    BotClarifyEnded,
    BotTenantLocked,
)
from hhcortex.domain.models import (
    BotClarifyPending,
    BotClarifyQuestion,
    BotClarifySession,
    BotInteraction,
    Issue,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Project,
    ProjectMember,
    Run,
    TelemetryContext,
    User,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.repo.bot_interactions import BotSendRoutePush, BotSendRoutePushChat


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC).replace(tzinfo=None)


async def _bind_clarify_user(store, bot, sender: str, user_id: int) -> None:
    now = _utc_now()
    token = await store.users.new_bot_binding_challenge(bot, sender, now, True)
    code = await store.users.claim_bot_binding_challenge(token, user_id, now)
    await store.users.confirm_bot_user_binding(bot, sender, code, now)


async def _group_chat_fixture() -> tuple[object, Service, NotificationBot]:
    store = await repo.open_test()
    try:
        for user_id, name in (
            (42, "owner"),
            (43, "member"),
            (44, "maint"),
            (45, "viewer"),
            (46, "outsider"),
        ):
            await store.users.put_user(
                User(id=user_id, login_name=name, chinese_name="用户" + name)
            )
        await store.projects.put_project(
            Project(
                id="p",
                key="LOOP",
                owner_id=42,
                members=[
                    ProjectMember(user_id=43, role="member"),
                    ProjectMember(user_id=44, role="maintainer"),
                    ProjectMember(user_id=45, role="viewer"),
                ],
            )
        )
        bot = NotificationBot(
            id="cfg-group",
            channel=BotChannelFeishu,
            bot_id="cli_g",
            project_id="p",
            owner_id=42,
            enabled=True,
            interaction_enabled=True,
            tenant_key="tk",
            tenant_state=BotTenantLocked,
        )
        await store.notifications.save_notification_bot_checked(bot, "secret", None)
        bot = await store.notifications.notification_bot(bot.id)
        for sender, user_id in (
            ("ou_owner", 42),
            ("ou_member", 43),
            ("ou_maint", 44),
            ("ou_viewer", 45),
            ("ou_outsider", 46),
        ):
            await _bind_clarify_user(store, bot, sender, user_id)
        return store, Service(store), bot
    except BaseException:
        await store.close()
        raise


def _card_click(
    sender: str, action: str, delivery: str, option: str, event_id: str
) -> InboundEvent:
    return InboundEvent(
        channel=ChannelFeishu,
        app_id="cli_g",
        tenant_key="tk",
        event_id=event_id,
        message_id="card:" + event_id,
        sender_id=sender,
        chat_id=sender,
        chat_type="single",
        msg_type="card_action",
        action=action,
        delivery_id=delivery,
        option=option,
        card_chat_id="oc_group",
        route=ReplyRoute(message_id="om_card"),
    )


async def test_group_notification_card_click_by_any_member():
    store, svc, bot = await _group_chat_fixture()
    try:
        now = _utc_now()
        run = Run(
            id="run-g",
            status="running",
            workflow_snapshot=WorkflowDefinition(
                name="研发交付",
                nodes=[WorkflowNode(id="n", name="需求定型", type="agent")],
            ),
            execution_context=TelemetryContext(project_id="p"),
            nodes={
                "n": NodeRun(
                    node_id="n", status="failed", attempt=1, error="模型调用失败"
                )
            },
        )
        await store.runs.put_run(run)
        delivery = NotificationDelivery(
            id="d-group",
            project_id="p",
            bot_id=bot.id,
            run_id=run.id,
            node_id="n",
            source_name="需求定型",
            event_type="failed",
            attempt=1,
            target_id="oc_group",
            target_type="group",
            origin="chat",
            content="需求：登录优化",
            status="sent",
            created_at=now,
            next_attempt_at=now,
        )
        await store.notifications.create_notification_delivery(delivery)
        for sender, want in (
            ("ou_stranger", "绑定平台账号"),
            ("ou_viewer", "没有该项目的执行权限"),
            ("ou_outsider", "没有该项目的执行权限"),
        ):
            ack = await svc.accept(
                None, bot, _card_click(sender, "retry", delivery.id, "", "e-" + sender)
            )
            assert not ack.accepted
            assert want in ack.toast
            assert ack.card is None

        # A disabled account is refused even though it is still a member.
        await store.users.set_user_disabled(44, True, "owner")
        ack = await svc.accept(
            None, bot, _card_click("ou_maint", "retry", delivery.id, "", "e-disabled")
        )
        assert not ack.accepted
        assert "已停用" in ack.toast
        await store.users.set_user_disabled(44, False, "owner")

        # A click from another group is not this card's.
        foreign = _card_click("ou_member", "retry", delivery.id, "", "e-foreign")
        foreign.card_chat_id = "oc_elsewhere"
        ack = await svc.accept(None, bot, foreign)
        if ack.accepted:
            item = await store.bot_interactions.bot_interaction(ack.interaction_id)
            assert item.send_route == BotSendRoutePush

        ack = await svc.accept(
            None, bot, _card_click("ou_member", "retry", delivery.id, "", "e-member")
        )
        assert ack.accepted
        assert ack.card is not None
        assert len(ack.card.actions) == 0
        assert "用户member 已提交「重试」" in ack.card.status
        item = await store.bot_interactions.bot_interaction(ack.interaction_id)
        conv = await store.bot_interactions.bot_conversation(item.conversation_id)
        assert conv.chat_type == "group"
        assert conv.chat_id == "oc_group"
        assert item.reply_route == "om_card"
        assert item.send_route == ""
        assert item.action == "retry"

        # DingTalk card callbacks carry no card message: the result is a new
        # group message.
        dt_ev = _card_click("ou_maint", "retry", delivery.id, "", "e-dt")
        dt_ev.route = ReplyRoute()
        dt_ev.card_chat_id = ""
        ack = await svc.accept(None, bot, dt_ev)
        item = await store.bot_interactions.bot_interaction(ack.interaction_id)
        assert item.send_route == BotSendRoutePushChat
    finally:
        await store.close()


async def _clarify_fixture_session(
    store, bot: NotificationBot, starter: str, starter_id: int
) -> tuple[BotClarifySession, BotInteraction]:
    await store.issues.put_issue(
        Issue(
            id="iss-c",
            project_id="p",
            number=7,
            title="登录优化",
            assignee_user_id=43,
        )
    )
    await store.bot_interactions.enqueue_bot_interaction(
        BotInteraction(
            id="msg-start",
            bot_id=bot.id,
            sender_id=starter,
            content="澄清 LOOP-7",
        ),
        "group",
        "oc_group",
    )
    start = await store.bot_interactions.bot_interaction("msg-start")
    sess = await store.assistant.create_bot_clarify_session(
        BotClarifySession(
            config_id=bot.id,
            project_id="p",
            conversation_id=start.conversation_id,
            chat_type="group",
            chat_id="oc_group",
            issue_id="iss-c",
            starter_sender=starter,
            starter_user_id=starter_id,
            status=BotClarifyConcluded,
            summary="只做手机号登录",
        )
    )
    post = BotInteraction(
        id="post-conclusion",
        bot_id=bot.id,
        sender_id=starter,
        action=ActionClarifyPost,
        delivery_id=sess.id,
        quote=ClarifyPostConclusion,
        content="LOOP-7「登录优化」 · 澄清结论\n只做手机号登录",
        reply="LOOP-7「登录优化」 · 澄清结论\n只做手机号登录",
        send_route=BotSendRoutePushChat,
    )
    await store.bot_interactions.enqueue_bot_interaction(post, "group", "oc_group")
    stored = await store.bot_interactions.bot_interaction(post.id)
    return sess, stored


async def test_clarify_card_buttons_and_permissions():
    store, svc, bot = await _group_chat_fixture()
    try:
        sess, post = await _clarify_fixture_session(store, bot, "ou_owner", 42)
        card = clarify_post_card(locale.CHINESE, post, post.reply)
        assert card is not None
        assert card.tag == "澄清结论"
        assert card.title == "LOOP-7「登录优化」 · 澄清结论"
        assert len(card.actions) == 3
        assert card.actions[0].key == ClarifyActionSave
        assert card.actions[0].ref == post.id
        raw = feishu_card_json(card).decode("utf-8")
        assert '"af_clarify":"' + sess.id + '"' in raw
        assert '"af_ref":"post-conclusion"' in raw
        assert '"template":"blue"' in raw

        # Feishu callbacks map the clarification button to an action event.
        ev = {
            "header": {"event_id": "cb1", "app_id": "cli_g", "tenant_key": "tk"},
            "event": {
                "operator": {"open_id": "ou_member", "tenant_key": "tk"},
                "action": {
                    "value": {
                        "af_action": ClarifyActionSave,
                        "af_clarify": sess.id,
                        "af_ref": post.id,
                    }
                },
                "context": {"open_message_id": "om_card", "open_chat_id": "oc_group"},
            },
        }
        mapped, ok = feishu_card_event(ev)
        assert ok
        assert mapped.action == ClarifyActionSave
        assert mapped.delivery_id == sess.id
        assert mapped.option == post.id
        assert mapped.card_chat_id == "oc_group"
        assert mapped.route.message_id == "om_card"
        del ev["event"]["action"]["value"]["af_ref"]
        assert feishu_card_event(ev)[1] is False

        # A plain member (not responsible for the requirement, not the
        # starter) cannot save; a viewer cannot even act.
        await store.issues.put_issue(
            Issue(
                id="iss-c",
                project_id="p",
                number=7,
                title="登录优化",
                assignee_user_id=44,
            )
        )
        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_member", ClarifyActionSave, sess.id, post.id, "c1"),
        )
        assert not ack.accepted
        assert "只有需求负责人" in ack.toast
        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_viewer", ClarifyActionSave, sess.id, post.id, "c2"),
        )
        assert not ack.accepted
        assert "执行权限" in ack.toast

        # Moving to another round is open to members, but only while answers
        # are collected.
        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_member", ClarifyActionNext, sess.id, post.id, "c3"),
        )
        assert not ack.accepted
        assert "收集回答" in ack.toast

        # The maintainer saves: queued in the group under the card, card locked.
        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_maint", ClarifyActionSaveStart, sess.id, post.id, "c4"),
        )
        assert ack.accepted
        assert ack.card is not None
        assert len(ack.card.actions) == 0
        assert "用户maint 已选择「保存并启动 LOOP」" in ack.card.status
        item = await store.bot_interactions.bot_interaction(ack.interaction_id)
        conv = await store.bot_interactions.bot_conversation(item.conversation_id)
        assert conv.chat_id == "oc_group"
        assert item.delivery_id == sess.id
        assert item.quote == post.id
        assert item.reply_route == "om_card"
        assert item.action == ClarifyActionSaveStart

        # Once the session has ended the card says so.
        await store.assistant.update_bot_clarify_session(
            sess.id, lambda s: setattr(s, "status", BotClarifyEnded)
        )
        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_owner", ClarifyActionSave, sess.id, post.id, "c5"),
        )
        assert not ack.accepted
        assert ack.card is not None
        assert ack.card.status == "这次澄清已结束"
    finally:
        await store.close()


async def test_clarify_confirm_card_only_for_the_speaker():
    store, svc, bot = await _group_chat_fixture()
    try:
        sess, _post = await _clarify_fixture_session(store, bot, "ou_owner", 42)
        msg = BotInteraction(
            id="msg-unsure",
            bot_id=bot.id,
            sender_id="ou_member",
            content="我觉得要发短信",
        )
        await store.bot_interactions.enqueue_bot_interaction(msg, "group", "oc_group")
        stored = await store.bot_interactions.bot_interaction(msg.id)

        def update(s: BotClarifySession) -> None:
            s.status = BotClarifyAsking
            s.questions = [
                BotClarifyQuestion(n=1, question="验收方式？"),
                BotClarifyQuestion(n=2, question="要不要短信？"),
            ]
            s.pending = [
                BotClarifyPending(
                    id=msg.id,
                    sender="ou_member",
                    name="用户member",
                    text="我觉得要发短信",
                    n=2,
                )
            ]

        await store.assistant.update_bot_clarify_session(sess.id, update)
        stored.reply = "用户member，这是对 Q2 的回答吗？"
        card = await svc.clarify_card_for(stored)
        assert card is not None
        assert card.title == "这是对 Q2 的回答吗？"
        assert len(card.actions) == 2
        assert card.actions[0].text == "是，记为 Q2"
        assert card.actions[0].ref == msg.id
        assert card.status == ""
        assert (
            await svc.clarify_card_for(
                BotInteraction(id="x", conversation_id=stored.conversation_id)
            )
            is None
        )

        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_owner", ClarifyActionYes, sess.id, msg.id, "y1"),
        )
        assert not ack.accepted
        assert "只有说这句话的人" in ack.toast

        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_member", ClarifyActionYes, sess.id, msg.id, "y2"),
        )
        assert ack.accepted
        assert ack.card is not None
        assert "已选择「是」" in ack.card.status

        ack = await svc.accept(
            None,
            bot,
            _card_click("ou_member", ClarifyActionNo, sess.id, "gone", "y3"),
        )
        assert not ack.accepted
        assert "已经确认过" in ack.toast
    finally:
        await store.close()


async def test_push_to_group_chats():
    feishu_seen: dict[str, str] = {}

    async def feishu_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/open-apis/auth/v3/tenant_access_token/internal":
            return httpx.Response(
                200, json={"code": 0, "tenant_access_token": "t", "expire": 7200}
            )
        if request.url.path == "/open-apis/im/v1/messages":
            body = json.loads(request.content.decode("utf-8"))
            feishu_seen["receive_type"] = request.url.params.get("receive_id_type", "")
            feishu_seen["receive_id"] = body.get("receive_id", "")
            return httpx.Response(
                200, json={"code": 0, "data": {"message_id": "om_1"}}
            )
        return httpx.Response(404, json={"code": 404})

    fch = new_feishu_channel()
    fch.http = httpx.AsyncClient(transport=httpx.MockTransport(feishu_handler))
    fbot = NotificationBot(id="cfg-fg", channel=ChannelFeishu, bot_id="cli")
    try:
        res = await fch.push(
            None,
            fbot,
            Credential(secret="s"),
            OutboundMessage(chat_id="oc_group", chat_type="group", text="x", send_key="k1"),
        )
        assert res.outcome == Delivered
        assert (feishu_seen["receive_type"], feishu_seen["receive_id"]) == (
            "chat_id",
            "oc_group",
        )
        res = await fch.push(
            None,
            fbot,
            Credential(secret="s"),
            OutboundMessage(chat_id="ou_1", chat_type="single", text="x", send_key="k2"),
        )
        assert res.outcome == Delivered
        assert feishu_seen["receive_type"] == "open_id"
    finally:
        await fch.http.aclose()

    paths: list[str] = []
    bodies: list[dict] = []

    async def ding_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1.0/oauth2/accessToken":
            return httpx.Response(200, json={"accessToken": "at", "expireIn": 7200})
        if request.url.path == "/v1.0/robot/groupMessages/send":
            bodies.append(json.loads(request.content.decode("utf-8")))
            paths.append(request.url.path)
            return httpx.Response(200, json={"processQueryKey": "pqk-group"})
        if request.url.path == "/v1.0/card/instances/createAndDeliver":
            bodies.append(json.loads(request.content.decode("utf-8")))
            paths.append(request.url.path)
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "deliverResults": [
                            {"success": True, "carrierId": "car-g"}
                        ]
                    },
                },
            )
        return httpx.Response(404, json={})

    dch = new_dingtalk_channel()
    dch.http = httpx.AsyncClient(transport=httpx.MockTransport(ding_handler))
    dbot = NotificationBot(
        id="cfg-dg",
        channel=ChannelDingTalk,
        bot_id="ding-app",
        credential_version=1,
    )
    forget_dingtalk_token(dbot)
    try:
        res = await dch.push(
            None,
            dbot,
            Credential(secret="s"),
            OutboundMessage(chat_id="cid-group", chat_type="group", text="进展"),
        )
        assert res.outcome == Delivered
        assert res.platform_message_id == "pqk-group"
        assert paths[0] == "/v1.0/robot/groupMessages/send"
        assert bodies[0]["openConversationId"] == "cid-group"
        assert bodies[0]["robotCode"] == "ding-app"

        dbot.card_template_id = "tpl.schema"
        res = await dch.push(
            None,
            dbot,
            Credential(secret="s"),
            OutboundMessage(
                chat_id="cid-group",
                chat_type="group",
                text="x",
                send_key="key-1",
                card=_make_test_card(),
            ),
        )
        card = bodies[-1]
        assert res.outcome == Delivered
        assert card["openSpaceId"] == "dtv1.card//IM_GROUP.cid-group"
        assert card.get("imRobotOpenDeliverModel") is None
        assert card["imGroupOpenDeliverModel"]["robotCode"] == "ding-app"
    finally:
        await dch.http.aclose()
        forget_dingtalk_token(dbot)


def _make_test_card():
    from test_botinteraction_push_card import make_test_card

    return make_test_card()