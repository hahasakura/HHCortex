"""Deterministic analysis of exported assistant diagnostics."""

from __future__ import annotations

import datetime as dt

from hhcortex import locale as _locale

from .models import (
    AssistantDiagnosticAssessment,
    AssistantDiagnostics,
)


def _append_unique(items: list[str], value: str) -> None:
    folded = value.casefold()
    if any(item.casefold() == folded for item in items):
        return
    items.append(value)


def _go_utc_format(value: dt.datetime) -> str:
    if value.tzinfo is not None:
        value = value.astimezone(dt.UTC).replace(tzinfo=None)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def analyze_diagnostic_tools(
    d: AssistantDiagnostics,
    a: AssistantDiagnosticAssessment,
    request_ids: set[str],
    trace_ids: set[str],
    *languages: str,
) -> int:
    """Record tool failure and unfinished-tool evidence; return pending tool count."""
    lang = languages[0] if languages else _locale.CHINESE
    tool_failures = 0
    pending = 0
    first_failed_tool = ""
    for t in d.tools:
        if t.status == "failed":
            tool_failures += 1
            if first_failed_tool == "":
                first_failed_tool = _locale.text(lang, "%s（来源：%s）", "%s (source: %s)") % (
                    t.name,
                    t.source,
                )
        if t.status in ("running", "unfinished"):
            if d.status != "running":
                t.status = "unfinished"
            pending += 1
            template = _locale.text(
                lang,
                "工具 %s（%s，来源：%s）有开始记录，未收到结束记录",
                "Tool %s (%s, source: %s) started with no completion record.",
            )
            a.evidence.append(template % (t.name, t.id, t.source))
        if t.request_id != "":
            request_ids.add(t.request_id)
        if t.trace_id != "":
            trace_ids.add(t.trace_id)
    if tool_failures > 0:
        template = _locale.text(
            lang,
            "记录到 %d 次工具失败（首个：%s）；工具错误本身不直接等同于整轮生成失败",
            "Recorded %d failed tool calls (first: %s). A tool failure may be recovered before the turn ends.",
        )
        a.evidence.append(template % (tool_failures, first_failed_tool))
    return pending


def analyze_assistant_diagnostics(d: AssistantDiagnostics | None, *languages: str) -> None:
    """Deterministic assessment over an exported file without database access.

    Separates terminal facts from unknown causes. Reports before version 2 are
    left untouched.
    """
    lang = languages[0] if languages else _locale.CHINESE
    if d is None or d.version < 2:
        return
    a = AssistantDiagnosticAssessment(
        outcome="undetermined",
        summary=_locale.text(
            lang,
            "现有证据不足以确认失败原因",
            "The available evidence does not establish the cause.",
        ),
    )
    d.assessment = a
    d.coverage = [
        _locale.text(
            lang,
            "采集平台生命周期、CLI 进程状态、原生错误元数据及工具调用状态；内容为脱敏后的有限片段。",
            "Evidence includes platform lifecycle, CLI process state, native error metadata, and tool status. "
            "Excerpts are limited and sanitized.",
        ),
        _locale.text(
            lang,
            "未采集提示词、思考正文、工具参数、成功工具输出、完整 stdout、环境变量或凭证。",
            "The report omits prompts, reasoning, tool arguments, successful tool output, full stdout, "
            "environment variables, and credentials.",
        ),
        _locale.text(
            lang,
            "CLI 未暴露的内部网络等待、死锁或上游账号状态无法从本文件确认。",
            "The report cannot establish internal network waits, deadlocks, or provider account status withheld "
            "by the CLI.",
        ),
    ]
    request_ids: set[str] = set()
    trace_ids: set[str] = set()
    pending = analyze_diagnostic_tools(d, a, request_ids, trace_ids, lang)
    has_early_error = False
    for attempt in d.attempts:
        if attempt.cli_version == "":
            _append_unique(
                a.unknowns,
                _locale.text(lang, "未采集到 CLI 版本。", "The CLI version was not recorded."),
            )
        if attempt.exit_code is not None:
            template = _locale.text(
                lang,
                "调用 %s 的进程退出码为 %d，协议结果为 %s",
                "Attempt %s exited with code %d. Protocol result: %s.",
            )
            a.evidence.append(template % (attempt.id, attempt.exit_code, attempt.status))
        if attempt.first_error is not None:
            has_early_error = True
            first = attempt.first_error
            desc = first.kind
            if first.status_code > 0:
                desc = f"{desc} (HTTP {first.status_code})"
            if first.request_id != "":
                request_ids.add(first.request_id)
            if first.trace_id != "":
                trace_ids.add(first.trace_id)
            template = _locale.text(
                lang,
                "调用 %s 首次捕获异常事件：%s",
                "First captured error event in attempt %s: %s",
            )
            a.evidence.append(template % (attempt.id, desc))
        p = attempt.process
        if p is not None:
            if p.state == "start_failed":
                template = _locale.text(
                    lang,
                    "调用 %s 的 CLI 进程启动失败",
                    "The CLI process failed to start for attempt %s.",
                )
                a.evidence.append(template % attempt.id)
            if p.signal != "":
                a.evidence.append(
                    _locale.text(lang, "调用 ", "Attempt ")
                    + attempt.id
                    + _locale.text(lang, " 收到进程信号 ", " received process signal ")
                    + p.signal
                )
                _append_unique(
                    a.unknowns,
                    _locale.text(
                        lang,
                        "进程信号不能单独证明 OOM、管理员操作或宿主机故障。",
                        "A process signal alone does not establish an out-of-memory condition, "
                        "administrator action, or host failure.",
                    ),
                )
            if p.state in ("running", "unknown_after_interruption") and d.status != "running":
                p.state = "unknown_after_interruption"
                template = _locale.text(
                    lang,
                    "调用 %s 在平台记录结束前仍处于运行态，未收到进程退出事件",
                    "Attempt %s was still running when platform records stopped. There was no exit event.",
                )
                a.evidence.append(template % attempt.id)
            if (
                d.status in ("running", "cancelled", "interrupted")
                and p.state != "start_failed"
                and p.stdout_lines == 0
                and p.stderr_lines == 0
            ):
                template = _locale.text(
                    lang,
                    "调用 %s 的 CLI 进程已启动（PID %d），但尚未产生任何 stdout/stderr 输出",
                    "The CLI started for attempt %s (PID %d) with no stdout or stderr yet.",
                )
                a.evidence.append(template % (attempt.id, p.pid))
        for event in attempt.events:
            if event.request_id != "":
                request_ids.add(event.request_id)
            if event.trace_id != "":
                trace_ids.add(event.trace_id)
    if d.termination is not None:
        code = d.termination.code
        if code == "USER_CANCELLED":
            a.outcome = "cancelled_by_user"
            if has_early_error:
                a.evidence.append(
                    _locale.text(
                        lang,
                        "用户停止前已捕获到 CLI 或上游错误（详见 firstError），可能是导致等待过久的原因",
                        "A CLI or provider error was recorded before the user stopped the turn. "
                        "See firstError for a possible cause of the delay.",
                    )
                )
        elif code == "USER_STEER":
            a.outcome = "redirected_by_user"
        else:
            a.outcome = "termination_recorded"
        a.summary = d.termination.message
        a.evidence.append(
            _locale.text(lang, "平台记录的结束原因：", "Termination code: ") + d.termination.code
        )
        if code == "CHECKPOINT_LOST":
            if d.last_checkpoint_at is not None:
                a.evidence.append(
                    _locale.text(lang, "最后一次运行实例心跳时间：", "Last instance heartbeat: ")
                    + _go_utc_format(d.last_checkpoint_at)
                )
            _append_unique(
                a.unknowns,
                _locale.text(
                    lang,
                    "只确认平台未继续保存执行状态；无法仅凭此记录区分进程崩溃、服务重启、OOM 或数据库写入中断。",
                    "The platform stopped saving execution state. This report cannot distinguish a crash, "
                    "restart, out-of-memory condition, or interrupted database write.",
                ),
            )
            _append_unique(
                a.next_steps,
                _locale.text(
                    lang,
                    "按 environment.instanceId、generationId 和 lastCheckpointAt 查询平台与宿主机日志。",
                    "Search platform and host logs using environment.instanceId, generationId, "
                    "and lastCheckpointAt.",
                ),
            )
    else:
        if d.status == "completed":
            a.outcome = "completed"
            a.summary = _locale.text(
                lang,
                "本轮已完成；CLI 警告和已恢复的工具错误仍保留供排查",
                "The turn completed. CLI warnings and recovered tool errors are available for investigation.",
            )
        elif d.status == "running":
            a.outcome = "pending"
            a.summary = _locale.text(
                lang,
                "本轮尚未结束，当前文件是执行现场快照",
                "The turn is still in progress. This report is a snapshot.",
            )
            if pending == 0:
                _append_unique(
                    a.unknowns,
                    _locale.text(
                        lang,
                        "未观察到正在执行的工具；无法仅凭没有输出区分模型推理等待、网络等待或 CLI 内部阻塞。",
                        "No tools were observed running. Lack of output cannot distinguish model inference, "
                        "network waits, or a stalled CLI.",
                    ),
                )
        elif d.status == "failed" and d.failure is not None:
            a.summary = d.failure.message
            a.evidence.append(
                _locale.text(lang, "失败阶段：", "Failure phase: ")
                + d.failure.phase
                + _locale.text(lang, "；分类：", "; code: ")
                + d.failure.code
            )
            if d.failure.code not in ("GENERATION_FAILED", "CLI_EXIT_NONZERO", "MISSING_RESULT"):
                a.outcome = "failure_observed"
            if d.failure.code in (
                "AUTHENTICATION_FAILED",
                "PERMISSION_DENIED",
                "RATE_LIMITED",
                "QUOTA_EXCEEDED",
                "UPSTREAM_UNAVAILABLE",
            ):
                _append_unique(
                    a.unknowns,
                    _locale.text(
                        lang,
                        "上游拒绝或服务异常已被观察到；账号配置、限流规则及服务内部原因需要上游记录确认。",
                        "A provider rejection or error was observed. Check provider logs for account settings, "
                        "rate limits, or service details.",
                    ),
                )
            elif d.failure.code == "NETWORK_ERROR":
                _append_unique(
                    a.unknowns,
                    _locale.text(
                        lang,
                        "连接失败的具体网络节点或代理原因未被 CLI 暴露。",
                        "The CLI did not identify the network component or proxy that caused the connection "
                        "failure.",
                    ),
                )
            elif d.failure.code in ("CLI_EXIT_NONZERO", "MISSING_RESULT", "GENERATION_FAILED"):
                _append_unique(
                    a.unknowns,
                    _locale.text(
                        lang,
                        "当前错误能确认执行失败，但不足以单独判定 CLI 内部根因。",
                        "The error confirms the execution failed but does not establish the cause inside the CLI.",
                    ),
                )
        elif d.status in ("interrupted", "cancelled"):
            _append_unique(
                a.unknowns,
                _locale.text(
                    lang,
                    "未记录明确的终止发起方；不能认定为用户主动停止。",
                    "The record does not identify what stopped the execution.",
                ),
            )
    if len(request_ids) > 0:
        _append_unique(
            a.next_steps,
            _locale.text(
                lang,
                "记录中包含真实 requestId，可据此关联上游模型服务或网关日志。",
                "Use requestId to correlate provider or gateway logs.",
            ),
        )
    if len(trace_ids) > 0:
        _append_unique(
            a.next_steps,
            _locale.text(
                lang,
                "记录中包含真实 traceId，可据此关联分布式链路日志。",
                "Use traceId to correlate distributed tracing logs.",
            ),
        )
    if d.status != "completed" and d.environment is not None and d.environment.instance_id != "":
        template = _locale.text(
            lang,
            "可在平台服务端日志检索 diagnostic=%s 与 instance=%s 查看完整后台记录。",
            "Search platform logs for diagnostic=%s and instance=%s to find the full server record.",
        )
        _append_unique(a.next_steps, template % (d.generation_id, d.environment.instance_id))
    if d.truncated:
        _append_unique(
            a.unknowns,
            _locale.text(
                lang,
                "部分证据已按上限截断；首次错误、起始片段及最近记录已分别保留，截断计数见 dropped。",
                "Some evidence was truncated. Initial excerpts, recent events, and the first error are retained. "
                "See dropped for counts.",
            ),
        )
    if len(a.unknowns) > 0 and d.status != "completed":
        _append_unique(
            a.next_steps,
            _locale.text(
                lang,
                "优先检查 firstError、失败/未完成工具（tools）、termination 和 timeline；无法确认的部分以 unknowns 为准。",
                "Start with firstError, failed or unfinished tools, termination, and timeline. "
                "See unknowns for unresolved details.",
            ),
        )


__all__ = [
    "analyze_assistant_diagnostics",
    "analyze_diagnostic_tools",
]