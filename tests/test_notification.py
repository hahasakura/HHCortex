"""Notification report, rendering, waiting and push helper tests."""

from __future__ import annotations

import dataclasses

import pytest

from hhcortex.domain import BotChannelFeishu, BotChannelWeCom, models
from hhcortex.notification import report as notif_report
from hhcortex.notification import service as notif_service
from hhcortex.notification.push import (
    PUSH_IDEMPOTENCY_WINDOW_US,
    PushTargetError,
    notification_backoff,
    plain_notification_text,
    push_channel,
)


def test_report_failure_reason_does_not_expose_raw_cli_output() -> None:
    assert notif_report.report_failure_reason(Exception(notif_report.ERR_REPORT_CREDENTIALS)) == (
        notif_report.ERR_REPORT_CREDENTIALS
    )
    raw = notif_report.report_failure_reason(Exception("raw key=private-secret"))
    assert "private-secret" not in raw
    assert raw == "整体汇报生成失败，已使用标准完成消息"
    assert notif_report.report_failure_reason(TimeoutError()) == "整体汇报生成超时"


async def test_render_ai_report_errors() -> None:
    request = models.NotificationReportRequest(
        binding=models.NotificationBinding(
            scope="run", events=["succeeded"], content_mode="ai"
        )
    )
    svc = notif_service.Service()
    _content, _source, err = await notif_report.render_ai_report(svc, None, models.Run(), "m", request)
    assert err == "独立汇报服务不可用"

    async def _failed(_ctx, _run, _model, _prompt):
        raise RuntimeError("generator failed")

    svc = notif_service.Service(generate_report=_failed)
    _content, _source, err = await notif_report.render_ai_report(svc, None, models.Run(), "m", request)
    assert err == "整体汇报生成失败，已使用标准完成消息"

    async def _blank(_ctx, _run, _model, _prompt):
        return models.AINotificationContent(title="t", body="  ")

    svc = notif_service.Service(generate_report=_blank)
    _content, _source, err = await notif_report.render_ai_report(svc, None, models.Run(), "m", request)
    assert err == "AI 未返回有效整体报告"


async def test_render_ai_report_renders_binding_template() -> None:
    request = models.NotificationReportRequest(
        binding=models.NotificationBinding(
            scope="run",
            events=["succeeded"],
            content_mode="ai",
            template="汇报\n{{ai.body}}",
        ),
        context=models.NotificationContext(result="节点原始输出"),
    )
    seen: dict[str, object] = {}

    async def _gen(_ctx, _run, model, _prompt):
        seen["model"] = model
        return models.AINotificationContent(title="整体成果", body="需求已交付")

    svc = notif_service.Service(generate_report=_gen)
    content, source, err = await notif_report.render_ai_report(svc, None, models.Run(), "model-x", request)
    assert err == ""
    assert seen["model"] == "model-x"
    assert source == "ai"
    assert "需求已交付" in content
    assert "节点原始输出" not in content


def test_waiting_node_stale() -> None:
    item = models.NotificationDelivery(node_id="n", attempt=2, rework_count=1)

    def waiting() -> models.NodeRun:
        return models.NodeRun(
            node_id="n", status="waiting_approval", attempt=2, rework_count=1
        )

    cases = [
        ("still waiting", "waiting", waiting, False),
        ("terminal run", "succeeded", waiting, True),
        ("node missing", "waiting", lambda: None, True),
        ("node no longer waiting", "running", lambda: dataclasses.replace(waiting(), status="running"), True),
        ("newer attempt", "waiting", lambda: dataclasses.replace(waiting(), attempt=3), True),
        ("newer rework", "waiting", lambda: dataclasses.replace(waiting(), rework_count=2), True),
    ]
    for name, status, node_factory, want in cases:
        run = models.Run(status=status, nodes={})
        node = node_factory()
        if node is not None:
            run.nodes["n"] = node
        assert notif_service.waiting_node_stale(run, item) is want, name
    assert notif_service.waiting_node_stale(models.Run(), item) is True


def test_plain_notification_text() -> None:
    raw = "# 标题\n> 引用 [链接](https://x.y/a) **粗**\n\n\n\n尾"
    out = plain_notification_text(raw)
    assert out == "标题\n引用 链接：\nhttps://x.y/a\n 粗\n\n尾"
    assert plain_notification_text("[https://x.y/a](https://x.y/a)") == "https://x.y/a"
    assert plain_notification_text('<font color="red">红</font>') == "红"


def test_notification_backoff_bounds() -> None:
    for attempts in range(8):
        delay = notification_backoff(attempts)
        base = (1 << min(attempts, 6)) * 10
        assert base <= delay <= base + 9


def test_push_channel_only_for_non_wecom() -> None:
    assert push_channel(models.NotificationBot(channel=BotChannelFeishu)) is True
    assert push_channel(models.NotificationBot(channel=BotChannelWeCom)) is False


def test_push_target_error_text() -> None:
    result = type("Result", (), {"safe_detail": "详情", "outcome": "rejected"})()
    assert str(PushTargetError(result)) == "详情"
    empty = type("Result", (), {"safe_detail": "", "outcome": "unknown"})()
    assert str(PushTargetError(empty)) == "试发失败：unknown"


def test_idempotency_window_matches_go() -> None:
    assert PUSH_IDEMPOTENCY_WINDOW_US == 55 * 60 * 1_000_000


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_report_prompt_includes_persisted_run_data(lang: str) -> None:
    definition = models.WorkflowDefinition(
        nodes=[models.WorkflowNode(id="n", name="实现")],
    )
    node_run = models.NodeRun(status="succeeded", output="最终验证通过")
    run = models.Run(
        id="r",
        status="succeeded",
        input="需求",
        workflow_snapshot=definition,
        nodes={"n": node_run},
        artifacts=[models.Artifact(name="验证报告", attempt=2, content="最新验证无错误")],
        execution_context=models.TelemetryContext(language=lang),
    )
    request = models.NotificationReportRequest(
        binding=models.NotificationBinding(scope="run", events=["succeeded"], content_mode="ai"),
        context=models.NotificationContext(values={"issue.title": "需求"}, result="节点原始输出"),
    )
    prompt = notif_report.report_prompt(run, request)
    assert "最终验证通过" in prompt
    assert "最新验证无错误" in prompt
    if lang == "en":
        assert prompt.startswith("Write an English completion report")
    else:
        assert "只允许调用 submit_notification_report" in prompt