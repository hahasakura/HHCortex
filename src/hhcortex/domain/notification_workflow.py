"""Workflow-level notification selection, reminders and SOP report assembly."""

from __future__ import annotations

import json

from hhcortex import locale as _locale

from .models import AINotificationContent, NotificationBinding, Run, WorkflowDefinition
from .notification_template import notification_text, parse_notification_result
from .workflow import localized_template


def workflow_notifications(workflow: WorkflowDefinition) -> list[NotificationBinding]:
    """Select one LOOP Bot, with compatibility for legacy node bindings.

    Explicit LOOP configuration takes precedence over all node configuration.
    """
    selected: NotificationBinding | None = None
    if workflow.notifications:
        selected = workflow.notifications[0]
    if selected is None:
        for node in workflow.nodes:
            for binding in node.notifications:
                if binding.scope == "run":
                    selected = binding
                    break
            if selected is not None:
                break
    if selected is None:
        for node in workflow.nodes:
            if node.notifications:
                first = node.notifications[0]
                selected = NotificationBinding(
                    bot_id=first.bot_id,
                    events=list(first.events),
                    template="",
                    scope=first.scope,
                    content_mode="ai",
                    ai_instruction="",
                    waiting_policy=first.waiting_policy,
                    mentions=first.mentions,
                )
                break
    if selected is None or selected.bot_id == "":
        return []
    from dataclasses import replace

    selected = replace(selected, scope="run", events=["succeeded"], content_mode="ai")
    return [selected]


def node_reminder_bindings(bindings: list[NotificationBinding], *languages: str) -> list[NotificationBinding]:
    """Node reminders always use platform status and never reuse an AI report."""
    lang = languages[0] if languages else _locale.CHINESE
    template = _locale.text(
        lang,
        "### {{status}}\n需求：{{issue.title}}\nLOOP：{{workflow}}\n节点：{{node}}\n{{error}}\n查看详情：{{url}}",
        "### {{status}}\nRequirement: {{issue.title}}\nLOOP: {{workflow}}\nNode: {{node}}\n{{error}}\nView details: {{url}}",
    )
    return [
        NotificationBinding(
            bot_id=binding.bot_id,
            mentions=binding.mentions,
            events=["waiting", "failed"],
            scope="node",
            waiting_policy="actionable",
            template=template,
        )
        for binding in bindings
    ]


_STATUS_LABELS_ZH = {
    "succeeded": "已完成",
    "failed": "失败",
    "skipped": "已跳过",
    "pending": "未执行",
    "running": "执行中",
    "waiting_approval": "待人工处理",
}
_STATUS_LABELS_EN = {
    "succeeded": "Completed",
    "failed": "Failed",
    "skipped": "Skipped",
    "pending": "Not started",
    "running": "Running",
    "waiting_approval": "Waiting for approval",
}


def build_workflow_notification_result(run: Run) -> str:
    """Combine contributions from every node in graph order."""
    lang = run.execution_context.language or _locale.CHINESE
    snapshot = localized_template(run.workflow_snapshot, lang)
    sections: list[str] = []
    generated_any = False
    simulated = False
    budget = 1200
    count = len(snapshot.nodes)
    if count > 0:
        budget = min(6000 // count, 1800)
    labels = _STATUS_LABELS_EN if lang == _locale.ENGLISH else _STATUS_LABELS_ZH
    for node in snapshot.nodes:
        status = _locale.text(lang, "未执行", "Not started")
        result = ""
        error_text = ""
        node_run = run.nodes.get(node.id)
        if node_run is not None:
            status = labels.get(node_run.status, node_run.status)
            result = node_run.output or ""
            error_text = node_run.error or ""
        ai, plain, generated = parse_notification_result(result)
        if generated:
            generated_any = True
            simulated = simulated or ai.simulated
            plain = ai.body or ai.summary
        section = (
            "### "
            + notification_text(node.name, 160)
            + _locale.text(lang, "（", " (")
            + status
            + _locale.text(lang, "）", ")")
        )
        text = notification_text(plain, budget)
        if text != "":
            section += "\n" + text
        if error_text != "":
            section += _locale.text(lang, "\n失败原因：", "\nFailure: ") + notification_text(error_text, 600)
        sections.append(section)
    body = "\n\n".join(sections)
    if not generated_any:
        return body
    content = AINotificationContent(
        title=snapshot.name + " · LOOP 已完成", summary=body, body=body, simulated=simulated
    )
    raw = json.dumps(content.to_wire(), ensure_ascii=False, separators=(",", ":"))
    return body + "\n\n```notification\n" + raw + "\n```"


__all__ = [
    "build_workflow_notification_result",
    "node_reminder_bindings",
    "workflow_notifications",
]