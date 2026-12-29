"""Bot interaction tests for cards, snapshot nodes, sender names and actions."""

from __future__ import annotations

import datetime as dt
import json

from hhcortex import repo
from hhcortex.botinteraction import (
    Service,
    actions_for_delivery,
    card_action_status,
    card_reason,
    card_rework_target,
    card_text,
    handled_card,
    notification_card,
    notification_card_actions,
    notification_card_details,
    snapshot_node,
    with_node_question,
)
from hhcortex.botinteraction.channel import InboundEvent
from hhcortex.botinteraction.channel_dingtalk import dingtalk_event, official_dingtalk_webhook
from hhcortex.botinteraction.channel_wecom import normalize_incoming, wecom_event
from hhcortex.botinteraction.socket import Frame
from hhcortex.domain.models import (
    BotInteraction,
    GateFinding,
    GateResult,
    NodeRun,
    NotificationBot,
    NotificationDelivery,
    Run,
    WorkflowDefinition,
    WorkflowNode,
)


def test_notification_card_shows_structured_reason_and_required_action():
    run = Run(
        workflow_snapshot=WorkflowDefinition(name="验收 LOOP"),
        nodes={
            "review": NodeRun(
                error="generic runner failed",
                gate_result=GateResult(
                    reason="缺少回滚方案，无法自动批准",
                    action_required="请负责人补充回滚方案",
                ),
            )
        },
    )
    item = NotificationDelivery(id="delivery", node_id="review", source_name="方案审查", event_type="waiting")
    card = notification_card(
        run,
        item,
        [],
        "### 需要人工处理\n需求：未关联需求\nLOOP：验收 LOOP\n节点：方案审查\ngeneric runner failed",
    )
    body = card["sub_title_text"]
    assert "缺少回滚方案" in body
    assert "请负责人补充回滚方案" in body
    assert "generic" not in body
    assert card["main_title"]["desc"] == "节点：方案审查"
    assert len(card["horizontal_content_list"]) == 3


def test_notification_card_reason_skips_loop_and_legacy_sop_lines():
    item = NotificationDelivery(node_id="missing", event_type="failed")
    for label in ("LOOP", "SOP"):
        reason, _ = card_reason(
            Run(),
            item,
            "### 节点失败\n需求：登录优化\n" + label + "：交付\n节点：实现\n构建失败\n查看详情：https://p.example",
        )
        assert reason == "构建失败"


def test_notification_card_failure_and_length_limits():
    run = Run(
        workflow_snapshot=WorkflowDefinition(name="模拟失败"),
        nodes={"fail": NodeRun(error="Run: exit status 1")},
    )
    item = NotificationDelivery(node_id="fail", event_type="failed")
    card = notification_card(run, item, [], "### 节点失败")
    assert "exit status 1" in card["sub_title_text"]
    run.nodes["fail"].gate_result = GateResult(
        reason="原因" * 100, action_required="补充" * 100
    )
    body = notification_card(run, item, [], "")["sub_title_text"]
    assert len(body) <= 112
    assert "待处理：" in body


def test_long_card_keeps_context_and_evidence_in_companion_message():
    reason = "回滚验证未完成，当前不能自动批准。\n" * 35
    run = Run(
        workflow_snapshot=WorkflowDefinition(name="后端交付 LOOP"),
        nodes={
            "review": NodeRun(
                gate_result=GateResult(
                    summary="缺少回滚验证，需要负责人确认",
                    reason=reason,
                    action_required="补充回滚演练结果",
                    findings=[GateFinding(title="回滚测试缺失", evidence="未找到 rollback-test.log")],
                )
            )
        },
    )
    item = NotificationDelivery(node_id="review", source_name="上线风险审查", event_type="waiting")
    content = "需求：DNS 消息去重与可靠投递优化"
    card = notification_card(run, item, [], content)
    assert "DNS" in card["main_title"]["title"]
    assert "负责人确认" in card["sub_title_text"]
    detail = notification_card_details(run, item, content)
    assert reason in detail
    assert "rollback-test.log" in detail
    assert "上线风险审查" in detail


def test_long_details_preserve_run_link_even_at_message_limit():
    run = Run(nodes={"fail": NodeRun(error="完整失败原因。" * 4000)})
    link = "https://hhcortex-test.example.com/#/runs/run-test"
    text = notification_card_details(run, NotificationDelivery(node_id="fail"), "需求：模拟验收", link)
    assert text.endswith("[查看运行详情](" + link + ")")
    assert len(text.encode("utf-8")) <= 16000
    assert "javascript:" not in notification_card_details(
        run, NotificationDelivery(node_id="fail"), "", "javascript:bad"
    )


def test_normalize_real_nested_template_card_callback():
    body = json.dumps(
        {
            "msgid": "click-real",
            "aibotid": "external",
            "chattype": "single",
            "from": {"userid": "user"},
            "msgtype": "event",
            "event": {
                "eventtype": "template_card_event",
                "template_card_event": {
                    "event_key": "retry",
                    "task_id": "delivery_abcdef123456",
                },
            },
        }
    )
    f = Frame(cmd="aibot_event_callback", headers={"req_id": "original-request"}, body=body)
    item, kind, chat, ok = normalize_incoming(NotificationBot(id="bot", bot_id="external"), f)
    assert ok
    assert item.action == "retry"
    assert item.delivery_id == "delivery"
    assert item.card_task_id == "delivery_abcdef123456"
    assert (kind, chat) == ("single", "user")


async def test_private_card_callback_resolves_exact_task_to_frozen_recipient():
    store = await repo.open_test()
    try:
        bot = NotificationBot(
            id="bot",
            bot_id="external",
            project_id="project",
            owner_id=1,
            enabled=True,
            interaction_enabled=True,
        )
        await store.notifications.save_notification_bot(bot, "s")
        delivery = NotificationDelivery(
            id="delivery",
            bot_id=bot.id,
            project_id=bot.project_id,
            target_id="openid-recipient",
            target_type="single",
        )
        await store.notifications.create_notification_delivery(delivery)
        card = BotInteraction(
            id=repo.bot_message_id(bot.id, "notification:" + delivery.id),
            bot_id=bot.id,
            action="notification",
            card_task_id="delivery_randomnonce",
        )
        await store.bot_interactions.enqueue_bot_interaction(card, "single", "openid-recipient")
        svc = Service(store)
        for name, task in (("valid", "delivery_randomnonce"), ("wrong", "delivery_wrongnonce")):
            body = json.dumps(
                {
                    "msgid": name,
                    "aibotid": "external",
                    "chattype": "single",
                    "from": {"userid": "internal-userid"},
                    "msgtype": "event",
                    "event": {
                        "eventtype": "template_card_event",
                        "template_card_event": {"event_key": "retry", "task_id": task},
                    },
                }
            )
            f = Frame(cmd="aibot_event_callback", headers={"req_id": name}, body=body)
            await svc.receive(None, bot, f, None)
            record = await store.bot_interactions.bot_interaction(repo.bot_message_id(bot.bot_id, name))
            conv = await store.bot_interactions.bot_conversation(record.conversation_id)
            want = "internal-userid"
            if name == "valid":
                want = "openid-recipient"
            assert conv.chat_id == want
            assert record.sender_id == "internal-userid"
    finally:
        await store.close()


def test_card_action_layout_adapts_to_operation_count():
    all_actions = [
        {"key": "approve", "text": "通过", "style": 1},
        {"key": "retry", "text": "重试", "style": 4},
        {"key": "reject", "text": "退回", "style": 4},
    ]
    for count in range(1, 4):
        buttons, menu = notification_card_actions(all_actions[:count])
        assert len(buttons) == count
        assert menu is None
        if count == 3:
            for button in buttons:
                if button["key"] != "reject":
                    assert len(button["text"]) <= 2
            assert buttons[2]["text"] == "返工"
            assert buttons[2]["key"] == "reject"
        else:
            assert buttons[0]["text"] == "通过并继续"
        assert all_actions[0]["text"] == "通过"


def test_card_identifies_rework_destination():
    run = Run(
        workflow_snapshot=WorkflowDefinition(
            nodes=[
                WorkflowNode(id="prepare", name="方案准备"),
                WorkflowNode(id="review", reject_to="prepare"),
            ]
        )
    )
    card = notification_card(run, NotificationDelivery(node_id="review"), [{"key": "reject"}], "")
    rows = card["horizontal_content_list"]
    assert rows[-1]["keyname"] == "返工到"
    assert rows[-1]["value"] == "方案准备"


def test_snapshot_node_and_missing_rework_target():
    run = Run(
        workflow_snapshot=WorkflowDefinition(
            nodes=[
                WorkflowNode(id="a", name="A"),
                WorkflowNode(id="b", name="B", type="script"),
            ]
        )
    )
    node, ok = snapshot_node(run, "b")
    assert ok and node.name == "B" and node.type == "script"
    node, ok = snapshot_node(run, "missing")
    assert not ok and node is None
    assert not snapshot_node(Run(), "a")[1]

    rework_run = Run(
        workflow_snapshot=WorkflowDefinition(
            nodes=[
                WorkflowNode(id="review", reject_to="gone"),
                WorkflowNode(id="plain"),
                WorkflowNode(id="fix", name="修复"),
            ]
        )
    )
    for node_id in ("review", "plain", "unknown"):
        assert card_rework_target(rework_run, node_id) == ""


async def test_actions_for_delivery_snapshot_buttons():
    store = await repo.open_test()
    try:
        cases = [
            (WorkflowNode(id="n", reject_to="fix"), "waiting_approval", "waiting", "reject", True, ""),
            (WorkflowNode(id="n"), "waiting_approval", "waiting", "reject", False, ""),
            (WorkflowNode(id="other", reject_to="fix"), "waiting_approval", "waiting", "reject", False, ""),
            (WorkflowNode(id="n", type="script"), "failed", "failed", "pass", False, ""),
            (WorkflowNode(id="n", type="script"), "failed", "failed", "retry", True, ""),
            (
                WorkflowNode(id="n", type="agent"),
                "waiting_approval",
                "waiting",
                "approve",
                False,
                "未收到 submit_gate_result",
            ),
            (
                WorkflowNode(id="n", type="agent"),
                "waiting_approval",
                "waiting",
                "retry",
                True,
                "未收到 submit_gate_result",
            ),
        ]
        for i, (definition, status, event, key, present, detail) in enumerate(cases):
            run = Run(
                id=f"snapshot-buttons-{i}",
                status="waiting",
                workflow_snapshot=WorkflowDefinition(nodes=[definition]),
                nodes={"n": NodeRun(node_id="n", status=status, error=detail)},
                created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
            )
            await store.runs.put_run(run)
            actions = await actions_for_delivery(
                store,
                NotificationDelivery(run_id=run.id, node_id="n", event_type=event),
            )
            keys = {a["key"] for a in actions}
            assert (key in keys) is present, (i, actions)
    finally:
        await store.close()


def test_card_text_actions_and_labels():
    from hhcortex.botinteraction.cards import action_label

    assert action_label(" approve ") == "通过并继续"
    assert action_label("unknown") == ""
    got = card_text(" **hello**  `world` ", 8)
    assert got.endswith("…")
    assert "*" not in got
    buttons, menu = notification_card_actions(
        [{"key": "approve", "style": 1}, {"key": "custom", "text": "Custom"}]
    )
    assert len(buttons) == 2 and menu is None
    assert buttons[0]["text"] == "通过并继续"
    assert handled_card("id", "done")["task_id"] == "id"
    short_run = Run(nodes={"n": NodeRun(error="short")})
    assert notification_card_details(short_run, NotificationDelivery(node_id="n"), "") == ""
    assert notification_card_details(short_run, NotificationDelivery(node_id="missing"), "") == ""


def test_dingtalk_event_carries_sender_name_and_truncates():
    bot = NotificationBot(id="cfg", channel="dingtalk", bot_id="ding-app")
    raw = json.dumps(
        {
            "msgId": "msg-n1",
            "senderStaffId": "staff-1",
            "conversationType": "1",
            "conversationId": "cid-1",
            "msgtype": "text",
            "text": {"content": "建个需求"},
            "senderNick": "  张三  ",
        }
    )
    ev, reason = dingtalk_event(bot, raw, "frame-n1", official_dingtalk_webhook)
    assert reason == ""
    assert ev.sender_id == "staff-1"
    assert ev.sender_name == "张三"
    item, drop = interaction_from_event_for_test(bot, ev)
    assert drop == "" and item.sender_name == "张三"

    bare, _ = dingtalk_event(
        bot,
        json.dumps(
            {
                "msgId": "msg-n2",
                "senderStaffId": "staff-1",
                "conversationType": "1",
                "conversationId": "cid-1",
                "msgtype": "text",
                "text": {"content": "x"},
            }
        ),
        "frame-n2",
        official_dingtalk_webhook,
    )
    assert bare.sender_name == ""

    for count in (64, 192):
        nick = "张" * count
        ev, reason = dingtalk_event(
            bot,
            json.dumps(
                {
                    "msgId": "msg-long-nick",
                    "senderStaffId": "staff-1",
                    "conversationType": "1",
                    "conversationId": "cid-1",
                    "msgtype": "text",
                    "text": {"content": "建个需求"},
                    "senderNick": nick,
                }
            ),
            "frame-long-nick",
            official_dingtalk_webhook,
        )
        item, drop = interaction_from_event_for_test(bot, ev)
        assert reason == "" and drop == ""
        assert item.sender_name == "张" * min(count, 191)


def interaction_from_event_for_test(bot, ev):
    from hhcortex.botinteraction.inbound import interaction_from_event

    return interaction_from_event(bot, ev)


def test_wecom_event_reports_no_sender_name():
    bot = NotificationBot(id="cfg", channel="wecom", bot_id="external")
    body = json.dumps(
        {
            "msgid": "m1",
            "aibotid": "external",
            "chatid": "c1",
            "chattype": "single",
            "from": {"userid": "wangxx"},
            "msgtype": "text",
            "text": {"content": "建个需求"},
        }
    )
    ev, ok = wecom_event(bot, Frame(cmd="aibot_msg_callback", body=body))
    assert ok and ev.sender_id == "wangxx" and ev.sender_name == ""
    item, drop = interaction_from_event_for_test(bot, ev)
    assert drop == "" and item.sender_name == ""


async def test_with_node_question_and_card_action_status():
    class Store:
        pass

    delivery = NotificationDelivery(id="d1", target_type="group")
    text = with_node_question("需求：A", "是否继续？", delivery)
    assert text.startswith("问题引用：d1\n")
    assert "问题：是否继续？" in text
    assert "回答方式：" in text
    assert with_node_question(text, "是否继续？", delivery).count("问题：是否继续？") == 1

    ev = InboundEvent(action="approve")
    assert card_action_status("张三 ", ev) == "张三 已提交「通过」"
    ev = InboundEvent(action="answer", text="可以")
    assert card_action_status("", ev) == "已提交答案：可以"


async def test_actions_for_delivery_branches():
    store = await repo.open_test()
    try:
        base = Run(
            id="cvs-actions",
            status="waiting",
            workflow_snapshot=WorkflowDefinition(
                nodes=[WorkflowNode(id="n", type="script", reject_to="fix")]
            ),
            nodes={
                "n": NodeRun(
                    node_id="n", status="waiting_approval", attempt=2, rework_count=1
                )
            },
            created_at=dt.datetime.now(dt.UTC).replace(tzinfo=None),
        )
        item = NotificationDelivery(
            run_id=base.id, node_id="n", attempt=2, rework_count=1, event_type="waiting"
        )
        for activity, status, event, minimum in (
            ("用户暂停", "waiting_approval", "waiting", 1),
            ("轮次用尽", "waiting_approval", "waiting", 2),
            ("review", "waiting_approval", "waiting", 2),
            ("", "failed", "failed", 1),
        ):
            run = Run(
                id=base.id,
                status="waiting",
                workflow_snapshot=base.workflow_snapshot,
                nodes={
                    "n": NodeRun(
                        node_id="n",
                        status=status,
                        attempt=2,
                        rework_count=1,
                        activity=activity,
                    )
                },
                created_at=base.created_at,
            )
            await store.runs.put_run(run)
            item.event_type = event
            actions = await actions_for_delivery(store, item)
            assert len(actions) >= minimum
            if status == "failed":
                assert all(a["key"] == "retry" for a in actions)

        await store.runs.put_run(
            Run(
                id="cvs-actions",
                status="succeeded",
                workflow_snapshot=base.workflow_snapshot,
                nodes=base.nodes,
                created_at=base.created_at,
            )
        )
        item.event_type = "waiting"
        assert await actions_for_delivery(store, item) == []

        await store.runs.put_run(
            Run(
                id="cvs-actions",
                status="waiting",
                workflow_snapshot=base.workflow_snapshot,
                nodes={
                    "n": NodeRun(
                        node_id="n", status="running", attempt=2, rework_count=1
                    )
                },
                created_at=base.created_at,
            )
        )
        item.event_type = ""
        assert await actions_for_delivery(store, item) == []
        item.attempt = 9
        assert await actions_for_delivery(store, item) == []
        assert await actions_for_delivery(store, NotificationDelivery(run_id="missing")) == []
    finally:
        await store.close()