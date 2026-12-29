"""Notification model, template validation and workflow tests."""

from __future__ import annotations

import hashlib

import pytest

from hhcortex import locale
from hhcortex.domain import notification, notification_template, notification_workflow
from hhcortex.domain.models import (
    AINotificationContent,
    BotMentions,
    NotificationBinding,
    NotificationBot,
    NotificationContext,
    Run,
    WorkflowDefinition,
    WorkflowNode,
)
from hhcortex.domain.user import DomainError

# --- Notification models ---


def test_notification_bot_channel_and_identity():
    bot = NotificationBot(id="cfg-1", bot_id="bot-1", credential_version=3, enabled=True, interaction_enabled=True)
    assert notification.channel_kind(bot) == "wecom"
    assert not notification.is_webhook(bot)
    assert notification.identity_scope(bot) == "bot-1"
    assert notification.lease_key(bot) == "bot-1"
    digest = hashlib.sha256(b"bot-1").hexdigest()
    assert notification.receive_slot(bot) == "wecom:" + digest
    assert notification.connection_fingerprint(bot) == "wecom|bot-1|3|1|1"
    assert notification.effective_write_approval(bot) == "auto"

    feishu = NotificationBot(id="cfg-2", bot_id="app-2", channel=" feishu ")
    assert notification.channel_kind(feishu) == "feishu"
    assert notification.identity_scope(feishu) == "cfg-2"
    assert notification.lease_key(feishu) == "feishu:" + hashlib.sha256(b"app-2").hexdigest()
    assert notification.effective_write_approval(feishu) == "readonly"
    feishu.write_approval = "confirm"
    assert notification.effective_write_approval(feishu) == "confirm"
    assert notification.connection_fingerprint(feishu) == "feishu|app-2|0|0|0"

    webhook = NotificationBot(id="cfg-3", bot_id="hook-3", channel="wecom_webhook", write_approval="bogus")
    assert notification.is_webhook(webhook)
    assert notification.effective_write_approval(webhook) == "readonly"
    ding = NotificationBot(id="cfg-4", bot_id="ding-4", channel="dingtalk")
    assert notification.channel_kind(ding) == "dingtalk"
    assert notification.effective_write_approval(ding) == "readonly"


def test_wecom_webhook_target_and_table_name():
    target = notification.wecom_webhook_target()
    assert target.id == "webhook"
    assert target.name == "Webhook 所在群聊"
    assert target.type == "group"
    assert notification.notification_delivery_table_name() == "notification_deliveries"


def test_clarify_and_draft_helpers():
    from hhcortex.domain import bot_clarify, bot_identity
    from hhcortex.domain.models import (
        BotClarifyAnswer,
        BotClarifyQuestion,
        BotClarifySession,
        BotDraftSOP,
        BotDraftSOPOption,
        BotPendingDraft,
        Issue,
        Project,
        ProjectMember,
    )

    for status in ("analyzing", "asking", "paused", "concluded", "saving"):
        assert bot_clarify.bot_clarify_active(status)
    for status in ("saved", "ended", "", "other"):
        assert not bot_clarify.bot_clarify_active(status)

    session = BotClarifySession(
        questions=[
            BotClarifyQuestion(n=1, answers=[BotClarifyAnswer(text="a")]),
            BotClarifyQuestion(n=3),
        ],
        general=[BotClarifyAnswer(text="g")],
    )
    assert bot_clarify.session_question(session, 3) is session.questions[1]
    assert bot_clarify.session_question(session, 2) is None
    assert bot_clarify.session_answer_count(session) == 2
    assert bot_clarify.session_unanswered(session) == [3]
    assert not bot_clarify.session_all_answered(session)
    session.questions[1].answers.append(BotClarifyAnswer(text="b"))
    assert bot_clarify.session_all_answered(session)
    assert bot_clarify.question_labels([1, 3]) == "Q1、Q3"
    assert bot_clarify.question_labels([]) == ""
    assert not bot_clarify.session_all_answered(BotClarifySession())

    project = Project(owner_id=10, members=[ProjectMember(user_id=20, role=" Maintainer ")])
    issue = Issue(assignee_user_id=30)
    assert not bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(starter_user_id=40), 0)
    assert bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(starter_user_id=40), 40)
    assert bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(), 10)
    assert bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(), 30)
    assert bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(), 20)
    assert not bot_clarify.clarify_save_allowed(project, issue, BotClarifySession(), 21)
    unassigned = Issue(assignee_user_id=0)
    assert not bot_clarify.clarify_save_allowed(project, unassigned, BotClarifySession(), 0)

    sop = BotDraftSOP(
        workflow_id="wf-1",
        workflows=[BotDraftSOPOption(id="wf-1", name="one")],
        repository_id="repo-1",
        repositories=[BotDraftSOPOption(id="repo-1", name="r")],
    )
    assert not bot_identity.draft_sop_allows(None, "wf-1")
    assert not bot_identity.draft_sop_allows_repository(None, "repo-1")
    assert bot_identity.draft_sop_allows(sop, "__default__")
    assert bot_identity.draft_sop_allows(sop, "wf-1")
    assert not bot_identity.draft_sop_allows(sop, "wf-2")
    assert bot_identity.draft_sop_allows_repository(sop, "__default__")
    assert bot_identity.draft_sop_allows_repository(sop, "repo-1")
    assert not bot_identity.draft_sop_allows_repository(sop, "repo-2")

    draft = BotPendingDraft()
    assert bot_identity.pending_draft_selected(draft) == "__default__"
    assert bot_identity.pending_draft_selected_repository(draft) == "__default__"
    draft.sop = sop
    assert bot_identity.pending_draft_selected(draft) == "wf-1"
    assert bot_identity.pending_draft_selected_repository(draft) == "repo-1"
    draft.choice = "wf-2"
    draft.repo_choice = "repo-2"
    assert bot_identity.pending_draft_selected(draft) == "wf-2"
    assert bot_identity.pending_draft_selected_repository(draft) == "repo-2"


# --- Notification templates ---


def test_flexible_notification_templates():
    binding = NotificationBinding(
        events=["succeeded"],
        template="需求 {{issue.title}} 已完成\n{{ai.summary}}\n{{url}}",
    )
    result = (
        "正常执行报告\n\n```notification\n"
        '{"title":"优化完成","summary":"校验逻辑已优化，相关测试通过。","body":"更完整的正文"}\n```'
    )
    content, source, err = notification_template.render_notification(
        binding,
        NotificationContext(values={"issue.title": "登录优化", "status": "流程已完成"}, result=result),
    )
    assert err is None
    assert source == "ai"
    assert content.startswith("需求 登录优化 已完成")
    assert "校验逻辑已优化" in content
    assert "节点已完成" not in content

    binding.template = "{{result}}"
    content, _, err = notification_template.render_notification(
        binding,
        NotificationContext(result="literal {{status}}", values={"status": "changed"}),
    )
    assert err is None
    assert content == "literal {{status}}"


def test_notification_ai_whole_body_and_fallback():
    binding = NotificationBinding(content_mode="ai", events=["succeeded"])
    content, source, err = notification_template.render_notification(
        binding, NotificationContext(values={"status": "已完成"}, result="执行结果")
    )
    assert err is None
    assert source == "result_fallback"
    assert "执行结果" in content

    content, source, err = notification_template.render_notification(
        binding,
        NotificationContext(values={"status": "失败"}, fallback="任务未执行，请到平台查看"),
    )
    assert err is None
    assert source == "context_fallback"
    assert "任务未执行" in content

    content, source, err = notification_template.render_notification(
        binding,
        NotificationContext(
            result='```notification\n{"title":"日报","summary":"摘要","body":"自定义内容","simulated":true}\n```'
        ),
    )
    assert err is None
    assert source == "simulated_ai"
    assert "日报" in content


def test_notification_validation_and_utf8():
    for binding in (
        NotificationBinding(events=["succeeded"], template="{{secret}}"),
        NotificationBinding(events=["succeeded"], template="{{unfinished"),
        NotificationBinding(events=["waiting"], scope="run"),
        NotificationBinding(events=["succeeded"], content_mode="unsupported"),
    ):
        with pytest.raises(DomainError):
            notification_template.validate_notification_binding(binding)

    text = notification_template.notification_text("汉" * 100, 40)
    assert len(text.encode("utf-8")) <= 40
    assert text.endswith("…")
    assert not notification_template.notification_uses_ai(
        NotificationBinding(template="https://ai.example/path")
    )
    assert notification_template.notification_uses_ai(NotificationBinding(template="{{ ai.summary }}"))
    assert "private-token" not in notification_template.notification_text("token=private-token", 100)


def test_waiting_notification_policy_validation():
    binding = NotificationBinding(events=["waiting"], waiting_policy="event", content_mode="ai")
    notification_template.validate_notification_binding(binding)
    binding.waiting_policy = "invalid"
    with pytest.raises(DomainError):
        notification_template.validate_notification_binding(binding)


# --- Notification template validation ---


def test_validate_notification_template():
    cases = [
        ("empty", "", ""),
        ("plain text", "流程已结束", ""),
        (
            "all supported variables",
            (
                "{{project}} {{ workflow }} {{node}} {{status}} {{url}} {{issue.title}} {{issue.id}} "
                "{{input}} {{result}} {{error}} {{task.name}} {{ai.summary}} {{ai.title}} {{ai.body}}"
            ),
            "",
        ),
        ("unknown variable", "{{status}} {{secret}}", "通知模板包含不支持的变量：secret"),
        ("unfinished placeholder", "{{unfinished", "通知模板的变量格式无效"),
        ("stray closing braces", "done }}", "通知模板的变量格式无效"),
        ("invalid variable name", "{{ 1abc }}", "通知模板的变量格式无效"),
    ]
    for _name, template, want in cases:
        if want == "":
            notification_template.validate_notification_template(template)
        else:
            with pytest.raises(DomainError) as exc:
                notification_template.validate_notification_template(template)
            assert str(exc.value) == want


def test_validate_notification_events():
    cases = [
        (["succeeded"], "", ""),
        (["succeeded", "failed", "waiting"], "node", ""),
        (["succeeded", "failed"], "run", ""),
        ([], "", "请选择通知触发条件"),
        (["succeeded", "failed", "waiting", "succeeded"], "", "请选择通知触发条件"),
        (["failed", "failed"], "", "不支持的通知触发条件"),
        (["started"], "", "不支持的通知触发条件"),
        (["succeeded", "waiting"], "run", "不支持的通知触发条件"),
    ]
    for events, scope, want in cases:
        if want == "":
            notification_template.validate_notification_events(events, scope)
        else:
            with pytest.raises(DomainError) as exc:
                notification_template.validate_notification_events(events, scope)
            assert str(exc.value) == want


def test_validate_notification_binding_check_order():
    cases = [
        ("valid", NotificationBinding(events=["succeeded"], template="{{status}}"), ""),
        ("scope before template", NotificationBinding(scope="bad", template="{{secret}}"), "通知触发范围无效"),
        (
            "template length before variables",
            NotificationBinding(template="{{secret}}" * 1201),
            "通知模板不能超过 12000 字节",
        ),
        (
            "instruction length before variables",
            NotificationBinding(ai_instruction="x" * 4001, template="{{secret}}"),
            "AI 通知编写要求不能超过 4000 字节",
        ),
        ("template before events", NotificationBinding(template="{{secret}}"), "通知模板包含不支持的变量：secret"),
        (
            "events last",
            NotificationBinding(template="{{status}}", scope="run", events=["waiting"]),
            "不支持的通知触发条件",
        ),
    ]
    for _name, binding, want in cases:
        if want == "":
            notification_template.validate_notification_binding(binding)
        else:
            with pytest.raises(DomainError) as exc:
                notification_template.validate_notification_binding(binding)
            assert str(exc.value) == want


# --- Default notification templates ---


def test_notification_template_defaults():
    cases = [
        (
            "custom template wins",
            NotificationBinding(content_mode="ai", scope="run", template="自定义 {{status}}"),
            "schedule_job",
            "自定义 {{status}}",
        ),
        (
            "blank template falls back",
            NotificationBinding(template="  \n"),
            "",
            "### {{status}}\n项目：{{project}}\n流程：{{workflow}}\n节点：{{node}}\n查看详情：{{url}}",
        ),
        (
            "ai mode beats run scope",
            NotificationBinding(content_mode="ai", scope="run"),
            "schedule_job",
            "### {{ai.title}}\n\n{{ai.body}}\n\n触发时状态：{{status}}\n\n{{url}}",
        ),
        (
            "run scope beats source type",
            NotificationBinding(scope="run"),
            "assistant_task",
            "### 需求「{{issue.title}}」的 LOOP 已完成\n\n{{result}}\n\n{{url}}",
        ),
        ("schedule job", NotificationBinding(), "schedule_job", "### {{task.name}} · {{status}}\n\n{{url}}"),
        ("assistant task", NotificationBinding(), "assistant_task", "### {{task.name}} · {{status}}\n\n{{url}}"),
        (
            "node default",
            NotificationBinding(),
            "run",
            "### {{status}}\n项目：{{project}}\n流程：{{workflow}}\n节点：{{node}}\n查看详情：{{url}}",
        ),
    ]
    for name, binding, source_type, want in cases:
        assert notification_template.notification_template(binding, source_type) == want, name


def test_render_notification_schedule_default_marker():
    from hhcortex.domain.constants import NotificationURLMarker

    binding = NotificationBinding(events=["succeeded"])
    content, source, err = notification_template.render_notification(
        binding,
        NotificationContext(source_type="schedule_job", values={"task.name": "日报", "status": "已完成"}),
    )
    assert err is None
    assert source == "template"
    assert content == "### 日报 · 已完成\n\n" + NotificationURLMarker


def test_english_notification_defaults_keep_project_content():
    from hhcortex.domain.constants import NotificationURLMarker

    binding = NotificationBinding(scope="run", events=["succeeded"])
    ctx = NotificationContext(
        language=locale.ENGLISH,
        values={"issue.title": "退款边界", "status": "Succeeded"},
        result="Verified all five cases.",
    )
    text, source, err = notification_template.render_notification(binding, ctx)
    assert err is None
    assert source == "template"
    assert text == "### LOOP completed for 退款边界\n\nVerified all five cases.\n\n" + NotificationURLMarker

    binding.content_mode = "ai"
    binding.ai_instruction = "保留交接清单"
    instructions = notification_template.notification_ai_instructions(
        [binding, NotificationBinding(content_mode="ai")], locale.ENGLISH
    )
    for want in ("# Notification content", "保留交接清单", "Summarize the completed work"):
        assert want in instructions


def test_clone_notification_bindings_copies_events():
    original = [NotificationBinding(bot_id="b", events=["succeeded"])]
    cloned = notification_template.clone_notification_bindings(original)
    cloned[0].events.append("failed")
    assert original[0].events == ["succeeded"]


def test_parse_notification_result_json_object():
    ai, plain, ok = notification_template.parse_notification_result(
        '{"notification":{"title":"T","summary":"S","body":""}}'
    )
    assert ok
    assert isinstance(ai, AINotificationContent)
    assert ai.title == "T"
    assert plain == '{"notification":{"title":"T","summary":"S","body":""}}'
    _, _, ok = notification_template.parse_notification_result(
        '```notification\n{"title":"x","summary":"","body":""}\n```'
    )
    assert not ok


# --- Notification workflow ---


def test_sop_report_includes_all_node_types_and_ai_contributions():
    run = Run(
        workflow_snapshot=WorkflowDefinition(
            name="交付",
            nodes=[
                WorkflowNode(id="a", name="需求分析", type="agent"),
                WorkflowNode(id="s", name="脚本验证", type="script"),
                WorkflowNode(id="g", name="人工确认", type="approval"),
                WorkflowNode(id="skip", name="备用方案", type="agent"),
            ],
        ),
    )
    from hhcortex.domain.models import NodeRun

    run.nodes = {
        "a": NodeRun(
            status="succeeded",
            output='```notification\n{"title":"单节点标题","summary":"明确验收标准","body":"明确验收标准"}\n```',
        ),
        "s": NodeRun(status="succeeded", output="测试通过"),
        "g": NodeRun(status="succeeded"),
        "skip": NodeRun(status="skipped"),
    }
    result = notification_workflow.build_workflow_notification_result(run)
    content, source, err = notification_template.render_notification(
        NotificationBinding(scope="run", events=["succeeded"], content_mode="ai"),
        NotificationContext(source_type="run", result=result, values={"status": "LOOP 已完成"}),
    )
    assert err is None
    assert source == "ai"
    for want in (
        "交付 · LOOP 已完成",
        "需求分析（已完成）",
        "明确验收标准",
        "脚本验证（已完成）",
        "测试通过",
        "人工确认（已完成）",
        "备用方案（已跳过）",
    ):
        assert want in content
    assert "单节点标题" not in content


def test_workflow_report_legacy_binding_precedence():
    wf = WorkflowDefinition(
        notifications=[NotificationBinding(bot_id="b", scope="run", events=["succeeded"], template="new")],
        nodes=[
            WorkflowNode(
                notifications=[NotificationBinding(bot_id="b", scope="run", events=["succeeded"], template="old")]
            )
        ],
    )
    bindings = notification_workflow.workflow_notifications(wf)
    assert len(bindings) == 1
    assert bindings[0].template == "new"


def test_workflow_notification_fallbacks_and_reminders():
    # Legacy run-scope node binding is preferred over per-node defaults.
    wf = WorkflowDefinition(
        nodes=[
            WorkflowNode(notifications=[NotificationBinding(bot_id="b1", scope="node")]),
            WorkflowNode(notifications=[NotificationBinding(bot_id="b2", scope="run", events=["failed"])]),
        ]
    )
    bindings = notification_workflow.workflow_notifications(wf)
    assert len(bindings) == 1
    assert bindings[0].bot_id == "b2"
    assert bindings[0].events == ["succeeded"]
    assert bindings[0].content_mode == "ai"

    # No explicit or run-scope configuration: first node binding becomes an AI run notification.
    legacy = WorkflowDefinition(
        nodes=[
            WorkflowNode(notifications=[NotificationBinding(bot_id="b3", template="old", content_mode="template")])
        ]
    )
    bindings = notification_workflow.workflow_notifications(legacy)
    assert len(bindings) == 1
    assert bindings[0].bot_id == "b3"
    assert bindings[0].template == ""
    assert bindings[0].content_mode == "ai"
    assert bindings[0].scope == "run"

    # Empty bot ID or no bindings produce nothing.
    assert notification_workflow.workflow_notifications(WorkflowDefinition()) == []
    assert (
        notification_workflow.workflow_notifications(
            WorkflowDefinition(notifications=[NotificationBinding(events=["succeeded"])])
        )
        == []
    )

    mentions = BotMentions(user_ids=["u1"])
    reminders = notification_workflow.node_reminder_bindings(
        [NotificationBinding(bot_id="b", mentions=mentions)], locale.ENGLISH
    )
    assert len(reminders) == 1
    reminder = reminders[0]
    assert reminder.bot_id == "b"
    assert reminder.mentions is mentions
    assert reminder.events == ["waiting", "failed"]
    assert reminder.scope == "node"
    assert reminder.waiting_policy == "actionable"
    assert reminder.template == (
        "### {{status}}\nRequirement: {{issue.title}}\nLOOP: {{workflow}}\nNode: {{node}}\n"
        "{{error}}\nView details: {{url}}"
    )
    zh_reminders = notification_workflow.node_reminder_bindings([NotificationBinding(bot_id="b")])
    assert zh_reminders[0].template == (
        "### {{status}}\n需求：{{issue.title}}\nLOOP：{{workflow}}\n节点：{{node}}\n{{error}}\n查看详情：{{url}}"
    )


def test_build_workflow_notification_result_english_and_errors():
    from hhcortex.domain.models import NodeRun

    run = Run(
        execution_context=Run().execution_context,
        workflow_snapshot=WorkflowDefinition(
            name="Delivery", nodes=[WorkflowNode(id="n", name="Check", type="script")]
        ),
    )
    run.execution_context.language = locale.ENGLISH
    run.nodes = {"n": NodeRun(status="failed", output="boom", error="exit 1")}
    result = notification_workflow.build_workflow_notification_result(run)
    assert result == "### Check (Failed)\nboom\nFailure: exit 1"

    run.nodes = {"n": NodeRun(status="succeeded", output='```notification\n{"title":"t","summary":"s","body":"b"}\n```')}
    result = notification_workflow.build_workflow_notification_result(run)
    assert result.startswith("### Check (Completed)\nb\n\n```notification\n")
    assert '"title":"Delivery · LOOP 已完成"' in result
    assert '"simulated"' not in result


def test_render_notification_invalid_result_errors():
    content, source, err = notification_template.render_notification(
        NotificationBinding(events=["bogus"], template="{{status}}"),
        NotificationContext(),
    )
    assert content == ""
    assert source == "invalid"
    assert isinstance(err, DomainError)