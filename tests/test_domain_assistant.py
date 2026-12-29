"""Assistant execution target, activity, diagnostics and preference tests."""

from __future__ import annotations

import datetime as dt

from hhcortex import locale
from hhcortex.domain import assistant, assistant_diagnostics
from hhcortex.domain.models import (
    ApprovalReviewAPIConfig,
    AssistantActivityEvent,
    AssistantCLIAttempt,
    AssistantDiagnosticAssessment,
    AssistantDiagnosticEnvironment,
    AssistantDiagnosticEvent,
    AssistantDiagnosticProcess,
    AssistantDiagnostics,
    AssistantDiagnosticTermination,
    AssistantDiagnosticTool,
    AssistantExecutionTarget,
    AssistantFailure,
    AssistantMessage,
    AssistantPreferences,
    AssistantReference,
    AssistantSession,
)

UTC = dt.UTC


def _joined(a: AssistantDiagnosticAssessment) -> str:
    return "\n".join(a.evidence) + "\n" + "\n".join(a.unknowns) + "\n" + "\n".join(a.next_steps)


# --- Assistant execution target ---


def test_assistant_session_execution_defaults_to_cloud():
    assert assistant.assistant_session_execution(AssistantSession()) == AssistantExecutionTarget(
        pool="cloud"
    )
    want = AssistantExecutionTarget(pool="runner", runner_id="r1")
    assert assistant.assistant_session_execution(AssistantSession(execution_target=want)) == want


def test_assistant_session_execution_locked():
    assert not assistant.assistant_session_execution_locked(AssistantSession())
    cases = {
        "flag": AssistantSession(execution_target_locked=True),
        "messages": AssistantSession(messages=[AssistantMessage(role="user")]),
        "run": AssistantSession(run_id="run-1"),
        "workspace": AssistantSession(workspace_run_id="ws-1"),
        "own workspaces": AssistantSession(own_workspace_run_ids=["ws-2"]),
        "subagent": AssistantSession(parent_session_id="parent"),
        "task": AssistantSession(task_id="task-1"),
    }
    for name, session in cases.items():
        assert assistant.assistant_session_execution_locked(session), name


def test_assistant_session_mode():
    assert assistant.assistant_session_mode(AssistantSession()) == "platform"
    assert assistant.assistant_session_mode(AssistantSession(runtime_mode="workspace")) == "workspace"


# --- Assistant preferences ---


def test_effective_approval_review_mode_and_sanitized():
    assert assistant.effective_approval_review_mode(AssistantPreferences()) == "follow"
    assert (
        assistant.effective_approval_review_mode(AssistantPreferences(approval_review_model="m1"))
        == "cli"
    )
    assert (
        assistant.effective_approval_review_mode(
            AssistantPreferences(approval_review_mode=" api ", approval_review_model="m1")
        )
        == "api"
    )
    prefs = AssistantPreferences(
        approval_review_mode="bogus",
        skills=["a", "b"],
        approval_review_api=ApprovalReviewAPIConfig(api_key=" secret ", api_key_clear=True),
    )
    out = assistant.sanitized_preferences(prefs)
    assert out.approval_review_mode == "follow"
    assert out.approval_review_api is not None
    assert out.approval_review_api.api_key == ""
    assert out.approval_review_api.api_key_configured
    assert not out.approval_review_api.api_key_clear
    # Source is untouched.
    assert prefs.approval_review_api.api_key == " secret "
    out.skills.append("c")
    assert prefs.skills == ["a", "b"]


def test_valid_assistant_workspace_driver():
    assert assistant.valid_assistant_workspace_driver("")
    assert assistant.valid_assistant_workspace_driver("docker")
    assert assistant.valid_assistant_workspace_driver("native")
    assert not assistant.valid_assistant_workspace_driver("seatbelt")
    assert not assistant.valid_assistant_workspace_driver("local")


def test_clone_assistant_references():
    refs = [AssistantReference(type="asset", id="a1")]
    cloned = assistant.clone_assistant_references(refs)
    assert cloned == refs
    cloned[0].name = "changed"
    assert refs[0].name == ""
    assert assistant.clone_assistant_references([]) is None
    assert assistant.clone_assistant_references(None) is None


# --- Assistant activity ---


def test_activity_dispatch_helpers():
    agent = AssistantActivityEvent(kind="tool", tool="agent", id="d1")
    assert assistant.activity_is_dispatch(agent)
    assert assistant.activity_is_dispatch(AssistantActivityEvent(kind="tool", tool="TASK"))
    assert not assistant.activity_is_dispatch(AssistantActivityEvent(kind="toolDone", tool="Agent"))
    assert assistant.activity_belongs_to_dispatch(agent, "")
    child = AssistantActivityEvent(kind="text", parent="d1")
    assert assistant.activity_belongs_to_dispatch(child, "d1")
    assert assistant.activity_belongs_to_dispatch(agent, "d1")
    assert not assistant.activity_belongs_to_dispatch(agent, "d2")


def test_compact_assistant_activity_truncates_recent_tools_and_keeps_text():
    events = [
        AssistantActivityEvent(kind="text", text="hello"),
        AssistantActivityEvent(kind="thinkingStart"),
        AssistantActivityEvent(kind="tool", tool="Bash", id="t1", text="x" * 200, detail="d", input="in"),
        AssistantActivityEvent(kind="tool", tool="Bash", id="t2", text="y" * 200, detail="d2", input="in2"),
        AssistantActivityEvent(kind="toolDone", id="t2", failed=True),
        AssistantActivityEvent(kind="answer", text="final"),
    ]
    out = assistant.compact_assistant_activity(events, 1)
    kinds = [e.kind for e in out]
    # t1 is outside the recent window and not a dispatch: dropped entirely.
    assert [e.id for e in out if e.kind == "tool"] == ["t2"]
    assert kinds[0] == "text"
    recent = next(e for e in out if e.kind == "tool")
    # Recent non-dispatch tool loses raw details and text is truncated to 120 runes.
    assert recent.detail == ""
    assert recent.input == ""
    assert recent.output == ""
    assert recent.text == "y" * 120
    # toolDone for a seen non-dispatch tool is dropped.
    assert all(e.kind != "toolDone" for e in out)
    assert out[-1].kind == "answer"
    # Source events are not mutated.
    assert events[3].detail == "d2"
    assert len(events[3].text) == 200


def test_compact_assistant_activity_subagent_and_delivery():
    events = [
        AssistantActivityEvent(kind="tool", tool="Agent", id="d1", text="spawn", input="task"),
        AssistantActivityEvent(kind="text", text="child", parent="d1", id="e1"),
        AssistantActivityEvent(kind="agentModel", parent="d1", model="m"),
        AssistantActivityEvent(kind="tool", tool="交付物", id="del1", parent="d1", input="x"),
        AssistantActivityEvent(kind="toolDone", id="del1", parent="d1", detail="d", text="t"),
        AssistantActivityEvent(kind="answerReset"),
    ]
    out = assistant.compact_assistant_activity(events, 5)
    kinds = [(e.kind, e.parent, e.id) for e in out]
    assert kinds[0] == ("tool", "", "d1")
    # text after dispatch is suppressed (parent branch only handles agentModel/delivery/recent)
    assert ("agentModel", "d1", "") in kinds
    assert ("tool", "d1", "del1") in kinds
    done = next(e for e in out if e.kind == "toolDone")
    assert done.detail == "" and done.text == "" and done.input == ""
    assert out[-1].kind == "answerReset"
    # dispatch tool cleared input
    assert out[0].input == ""


def test_compact_assistant_activity_synthetic_dispatch_and_thinking_boundary():
    events = [
        AssistantActivityEvent(kind="text", text="thinking out loud"),
        AssistantActivityEvent(kind="text", text="child without dispatch", parent="orphan"),
        AssistantActivityEvent(kind="status", text=""),
        AssistantActivityEvent(kind="thinking", text="x"),
        AssistantActivityEvent(kind="toolDone", id="unknown-fail", failed=True),
        AssistantActivityEvent(kind="tool", tool="", id="d2"),
    ]
    out = assistant.compact_assistant_activity(events, 10)
    # An orphan child opens a synthetic dispatch and suppresses later text rows;
    # non-dispatch tools outside the recent window and empty status are dropped.
    assert [(e.kind, e.parent) for e in out] == [("text", ""), ("agentModel", "orphan")]


def test_compact_assistant_activity_inserts_thinking_boundary_after_text():
    events = [
        AssistantActivityEvent(kind="text", text="answer so far"),
        AssistantActivityEvent(kind="thinking", text="more"),
        AssistantActivityEvent(kind="tool", tool="", id="d2"),
    ]
    out = assistant.compact_assistant_activity(events, 10)
    assert [e.kind for e in out] == ["text", "thinkingStart"]
    # tool with empty name and unknown dispatch id is registered but not emitted
    events2 = [
        AssistantActivityEvent(kind="text", text="answer so far"),
        AssistantActivityEvent(kind="tool", tool="", id="d2"),
        AssistantActivityEvent(kind="toolDone", id="d2", failed=True),
    ]
    out2 = assistant.compact_assistant_activity(events2, 10)
    assert [e.kind for e in out2] == ["text", "thinkingStart"]


# --- Assistant diagnostic tools ---


def test_analyze_diagnostic_tools_collects_evidence_and_ids():
    d = AssistantDiagnostics(
        status="failed",
        tools=[
            AssistantDiagnosticTool(id="t1", name="Bash", source="cli", status="failed", request_id="req-1"),
            AssistantDiagnosticTool(id="t2", name="Read", source="mcp", status="running", trace_id="trace-1"),
            AssistantDiagnosticTool(id="t3", name="Edit", source="cli", status="failed"),
            AssistantDiagnosticTool(
                id="t4", name="Grep", source="cli", status="completed", request_id="req-2"
            ),
        ],
    )
    a = AssistantDiagnosticAssessment()
    request_ids: set[str] = set()
    trace_ids: set[str] = set()
    pending = assistant_diagnostics.analyze_diagnostic_tools(d, a, request_ids, trace_ids)
    assert pending == 1
    assert d.tools[1].status == "unfinished"
    assert a.evidence == [
        "工具 Read（t2，来源：mcp）有开始记录，未收到结束记录",
        "记录到 2 次工具失败（首个：Bash（来源：cli））；工具错误本身不直接等同于整轮生成失败",
    ]
    assert request_ids == {"req-1", "req-2"}
    assert trace_ids == {"trace-1"}


def test_analyze_diagnostic_tools_keeps_running_tool_while_generation_runs():
    d = AssistantDiagnostics(
        status="running",
        tools=[AssistantDiagnosticTool(id="t1", name="Bash", source="cli", status="running")],
    )
    a = AssistantDiagnosticAssessment()
    pending = assistant_diagnostics.analyze_diagnostic_tools(d, a, set(), set())
    assert pending == 1
    assert d.tools[0].status == "running"
    assert len(a.evidence) == 1


def test_analyze_diagnostic_tools_without_tools_adds_nothing():
    d = AssistantDiagnostics(status="completed")
    a = AssistantDiagnosticAssessment()
    assert assistant_diagnostics.analyze_diagnostic_tools(d, a, set(), set()) == 0
    assert a.evidence == []


# --- Assistant diagnostic analysis ---


def test_analyze_diagnostics_idempotency_and_boundaries():
    started = dt.datetime(2026, 11, 13, 8, 0, 0, tzinfo=UTC)
    checkpoint = started + dt.timedelta(seconds=12)
    report = AssistantDiagnostics(
        version=2,
        generation_id="gen-hang-01",
        session_id="sess-01",
        status="interrupted",
        started_at=started,
        updated_at=checkpoint + dt.timedelta(minutes=1),
        last_checkpoint_at=checkpoint,
        environment=AssistantDiagnosticEnvironment(platform_version="v0.9.0", instance_id="api-node-a"),
        termination=AssistantDiagnosticTermination(
            at=checkpoint + dt.timedelta(minutes=1),
            code="CHECKPOINT_LOST",
            source="platform",
            message="超过 45 秒未收到运行实例心跳，生成已中断",
        ),
        attempts=[
            AssistantCLIAttempt(
                id="gen-hang-01/1",
                engine="codex",
                status="running",
                process=AssistantDiagnosticProcess(pid=4321, state="running", stdout_lines=0, stderr_lines=0),
            )
        ],
        tools=[
            AssistantDiagnosticTool(
                id="gateway/1",
                attempt_id="gen-hang-01/1",
                source="gateway",
                name="tapd__stories_list",
                status="running",
                started_at=started + dt.timedelta(seconds=2),
            )
        ],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(report)
    first_evidence_count = len(report.assessment.evidence)
    assert report.tools[0].status == "unfinished"
    assert report.attempts[0].process.state == "unknown_after_interruption"
    assistant_diagnostics.analyze_assistant_diagnostics(report)
    assert len(report.assessment.evidence) == first_evidence_count
    joined = (
        "\n".join(report.assessment.evidence)
        + "\n"
        + "\n".join(report.assessment.next_steps)
    )
    for want in ("tapd__stories_list", "CHECKPOINT_LOST", "2026-11-13T08:00:12Z", "PID 4321", "api-node-a"):
        assert want in joined


def test_analyze_diagnostics_user_cancel_with_early_error():
    now = dt.datetime.now(UTC)
    report = AssistantDiagnostics(
        version=2,
        generation_id="gen-cancel-401",
        session_id="sess-02",
        status="cancelled",
        started_at=now,
        updated_at=now,
        termination=AssistantDiagnosticTermination(
            at=now, code="USER_CANCELLED", source="platform", message="用户主动停止了本轮生成"
        ),
        attempts=[
            AssistantCLIAttempt(
                id="gen-cancel-401/1",
                engine="codex",
                cli_version="0.163.0",
                status="cancelled",
                first_error=AssistantDiagnosticEvent(
                    at=now,
                    kind="cli.stderr.sampling_error",
                    status_code=401,
                    request_id="req-early-401",
                    message="unexpected status 401 Unauthorized",
                ),
            )
        ],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(report)
    assert report.assessment.outcome == "cancelled_by_user"
    joined = (
        "\n".join(report.assessment.evidence)
        + "\n"
        + "\n".join(report.assessment.next_steps)
    )
    for want in ("firstError", "HTTP 401", "requestId"):
        assert want in joined


def test_analyze_diagnostics_skips_nil_and_legacy():
    assistant_diagnostics.analyze_assistant_diagnostics(None)
    legacy = AssistantDiagnostics(version=1, status="failed", failure=AssistantFailure(code="NETWORK_ERROR"))
    assistant_diagnostics.analyze_assistant_diagnostics(legacy)
    assert legacy.assessment is None
    assert legacy.coverage == []


def test_analyze_diagnostics_failure_classification():
    cases = [
        ("AUTHENTICATION_FAILED", "failure_observed", "上游拒绝或服务异常已被观察到"),
        ("RATE_LIMITED", "failure_observed", "上游拒绝或服务异常已被观察到"),
        ("UPSTREAM_UNAVAILABLE", "failure_observed", "上游拒绝或服务异常已被观察到"),
        ("NETWORK_ERROR", "failure_observed", "连接失败的具体网络节点"),
        ("CLI_EXIT_NONZERO", "undetermined", "不足以单独判定 CLI 内部根因"),
        ("MISSING_RESULT", "undetermined", "不足以单独判定 CLI 内部根因"),
        ("GENERATION_FAILED", "undetermined", "不足以单独判定 CLI 内部根因"),
        ("CLI_NOT_INSTALLED", "failure_observed", ""),
    ]
    for code, outcome, unknown in cases:
        report = AssistantDiagnostics(
            version=2,
            generation_id="gen-" + code,
            status="failed",
            failure=AssistantFailure(code=code, phase="cli", message="失败：" + code),
            environment=AssistantDiagnosticEnvironment(instance_id="api-1"),
            attempts=[AssistantCLIAttempt(id="a/1", cli_version="1.0.0", status="failed")],
        )
        assistant_diagnostics.analyze_assistant_diagnostics(report)
        a = report.assessment
        assert a.outcome == outcome
        assert a.summary == "失败：" + code
        joined = _joined(a)
        assert "失败阶段：cli；分类：" + code in joined
        if unknown != "":
            assert unknown in joined
        if unknown == "":
            assert list(a.unknowns) == []
        assert f"diagnostic=gen-{code} 与 instance=api-1" in joined


def test_analyze_diagnostics_failed_without_detail():
    report = AssistantDiagnostics(version=2, status="failed")
    assistant_diagnostics.analyze_assistant_diagnostics(report)
    assert report.assessment.outcome == "undetermined"
    assert report.assessment.summary == "现有证据不足以确认失败原因"


def test_analyze_diagnostics_termination_outcomes():
    now = dt.datetime(2026, 11, 13, 9, 0, 0, tzinfo=UTC)
    for code, outcome in {
        "USER_STEER": "redirected_by_user",
        "SERVER_SHUTDOWN": "termination_recorded",
        "CHECKPOINT_LOST": "termination_recorded",
    }.items():
        report = AssistantDiagnostics(
            version=2,
            status="interrupted",
            termination=AssistantDiagnosticTermination(at=now, code=code, message="结束：" + code),
            attempts=[
                AssistantCLIAttempt(
                    id="t/1", cli_version="1", first_error=AssistantDiagnosticEvent(kind="cli.stderr")
                )
            ],
        )
        assistant_diagnostics.analyze_assistant_diagnostics(report)
        a = report.assessment
        assert a.outcome == outcome
        assert a.summary == "结束：" + code
        joined = _joined(a)
        assert "平台记录的结束原因：" + code in joined
        assert "用户停止前" not in joined
        assert "最后一次运行实例心跳时间" not in joined
        assert ("只确认平台未继续保存执行状态" in joined) == (code == "CHECKPOINT_LOST")


def test_analyze_diagnostics_status_without_termination():
    completed = AssistantDiagnostics(
        version=2,
        status="completed",
        environment=AssistantDiagnosticEnvironment(instance_id="api-1"),
        tools=[
            AssistantDiagnosticTool(id="x", name="read", source="cli", status="failed", request_id="req-1")
        ],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(completed)
    assert completed.assessment.outcome == "completed"
    joined = _joined(completed.assessment)
    assert "记录到 1 次工具失败（首个：read（来源：cli））" in joined
    assert "requestId" in joined
    assert "instance=api-1" not in joined

    running = AssistantDiagnostics(
        version=2,
        status="running",
        attempts=[
            AssistantCLIAttempt(
                id="r/1", cli_version="1", process=AssistantDiagnosticProcess(pid=77, state="running")
            )
        ],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(running)
    a = running.assessment
    joined = _joined(a)
    assert a.outcome == "pending"
    assert running.attempts[0].process.state == "running"
    assert "未观察到正在执行的工具" in joined
    assert "PID 77" in joined

    busy = AssistantDiagnostics(
        version=2,
        status="running",
        tools=[AssistantDiagnosticTool(id="g/1", name="tapd", source="gateway", status="running")],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(busy)
    assert busy.tools[0].status == "running"
    assert "未观察到正在执行的工具" not in _joined(busy.assessment)

    for status in ("interrupted", "cancelled"):
        report = AssistantDiagnostics(version=2, status=status)
        assistant_diagnostics.analyze_assistant_diagnostics(report)
        joined = _joined(report.assessment)
        assert report.assessment.outcome == "undetermined"
        assert "不能认定为用户主动停止" in joined
        assert "优先检查 firstError" in joined


def test_analyze_diagnostics_process_signals_and_identifiers():
    exit_code = 137
    report = AssistantDiagnostics(
        version=2,
        status="failed",
        truncated=True,
        attempts=[
            AssistantCLIAttempt(
                id="p/1",
                status="failed",
                exit_code=exit_code,
                process=AssistantDiagnosticProcess(state="exited", signal="killed", stdout_lines=3),
            ),
            AssistantCLIAttempt(
                id="p/2",
                status="failed",
                process=AssistantDiagnosticProcess(state="start_failed"),
                events=[AssistantDiagnosticEvent(kind="cli.error", trace_id="trace-9")],
            ),
        ],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(report)
    a = report.assessment
    joined = _joined(a)
    for want in (
        "调用 p/1 的进程退出码为 137，协议结果为 failed",
        "调用 p/1 收到进程信号 killed",
        "进程信号不能单独证明 OOM",
        "调用 p/2 的 CLI 进程启动失败",
        "traceId",
        "部分证据已按上限截断",
    ):
        assert want in joined
    assert "\n".join(a.unknowns).count("未采集到 CLI 版本") == 1
    assert "requestId" not in joined


def test_analyze_diagnostics_english_copy():
    report = AssistantDiagnostics(
        version=2,
        generation_id="gen-en",
        status="failed",
        failure=AssistantFailure(code="NETWORK_ERROR", phase="cli", message="boom"),
        environment=AssistantDiagnosticEnvironment(instance_id="api-1"),
        attempts=[AssistantCLIAttempt(id="a/1", cli_version="1", status="failed")],
    )
    assistant_diagnostics.analyze_assistant_diagnostics(report, locale.ENGLISH)
    a = report.assessment
    assert a.summary == "boom"
    joined = _joined(a)
    assert "Failure phase: cli; code: NETWORK_ERROR" in joined
    assert "The CLI did not identify the network component" in joined
    assert "Search platform logs for diagnostic=gen-en and instance=api-1" in joined
    assert "Start with firstError" in joined
    assert "Evidence includes platform lifecycle" in report.coverage[0]