"""Agent effort, user, token pricing and schedule usage tests."""

from __future__ import annotations

import math

import pytest

from hhcortex.domain import schedule_execution, shared_schedule, token_pricing, user
from hhcortex.domain.constants import AnalyticsUSDToCNY, CodeBuddyCloudHosted, CodeBuddySelfHosted
from hhcortex.domain.models import (
    ScheduleJob,
    ScheduleJobExecution,
    ScheduleParameter,
    SharedScheduleVersion,
    TokenUsage,
)
from hhcortex.domain.user import DomainError


@pytest.mark.parametrize(
    ("kind", "want"),
    [
        ("opencode", True),
        ("  Cursor  ", True),
        ("ZCODE", True),
        ("pi", True),
        ("codex", False),
        ("claude-code", False),
        ("codebuddy", False),
        ("", False),
        ("open code", False),
    ],
)
def test_is_agent_cli_kind_matches_case_insensitively_after_trim(kind, want):
    assert user.is_agent_cli_kind(kind) is want


@pytest.mark.parametrize(
    ("effort", "kind", "want_err"),
    [
        ("", "unknown", ""),
        ("   ", "codex", ""),
        ("ultra", "codex", ""),
        (" max ", "claude-code", ""),
        ("minimal", " pi ", ""),
        ("high", "kimi", ""),
        ("thinking", "kimi", ""),
        ("none", "kimi", ""),
        ("none", "dsh", ""),
        ("max", "zcode", ""),
        ("medium", "kimi", "思考强度取值不被当前 CLI 支持"),
        ("medium", "dsh", "思考强度取值不被当前 CLI 支持"),
        ("none", "zcode", "思考强度取值不被当前 CLI 支持"),
        ("high", "unknown", "当前 CLI 不支持设置思考强度"),
        ("ultracode", "codex", "思考强度取值不被当前 CLI 支持"),
        ("HIGH", "codex", "思考强度取值不被当前 CLI 支持"),
        ("xhigh", "opencode", "思考强度取值不被当前 CLI 支持"),
    ],
)
def test_validate_agent_effort_checks_published_levels(effort, kind, want_err):
    if want_err == "":
        user.validate_agent_effort(effort, kind)
    else:
        with pytest.raises(DomainError) as exc:
            user.validate_agent_effort(effort, kind)
        assert str(exc.value) == want_err


def test_normalize_codebuddy_internet_environment():
    cases = {
        "": "",
        "  ": "",
        "public": "",
        "INTL": "",
        "international": "",
        "国际站": "",
        "internal": "internal",
        " China ": "internal",
        "cn": "internal",
        "国内站": "internal",
        "ioa": "ioa",
        "iOA": "ioa",
        "CloudHosted": CodeBuddyCloudHosted,
        "selfhosted": CodeBuddySelfHosted,
    }
    for raw, want in cases.items():
        got, ok = user.normalize_codebuddy_internet_environment(raw)
        assert ok and got == want, raw
    for raw in ("intranet", "国内", "io a"):
        got, ok = user.normalize_codebuddy_internet_environment(raw)
        assert not ok and got == "", raw


def test_analytics_token_pricing():
    cases = [
        (
            "Claude native excludes caches",
            "claude-opus-4.6-1m",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000),
            False,
            (5 + 25 + 0.5 + 6.25) * 7,
            True,
        ),
        (
            "inclusive input does not double charge cache",
            "claude-sonnet-4-6",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=500_000),
            True,
            (1.5 + 0.15 + 15) * 7,
            True,
        ),
        (
            "reported amount precedes public CNY price",
            "glm-5.3-flash-ioa",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=0.001, cost_status="reported"),
            False,
            0.007,
            True,
        ),
        (
            "unreported amount uses public CNY price",
            "glm-5.3-flash-ioa",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=0.001),
            False,
            3.6,
            True,
        ),
        (
            "reported zero stays zero",
            "claude-opus-4-6",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_status="reported"),
            False,
            0,
            True,
        ),
        (
            "reported amount needs neither model nor tokens",
            "",
            TokenUsage(cost_usd=0.5, cost_status="reported"),
            False,
            3.5,
            True,
        ),
        (
            "invalid reported amount falls back to public price",
            "glm-5.3-flash",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=-1, cost_status="reported"),
            False,
            3.6,
            True,
        ),
        (
            "nonfinite report cannot poison totals",
            "glm-5.3-flash",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=math.inf, cost_status="reported"),
            False,
            3.6,
            True,
        ),
        (
            "adapter estimate is replaced by public fallback",
            "glm-5.3-flash",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cost_usd=0.001, cost_status="estimated"),
            False,
            3.6,
            True,
        ),
        (
            "DeepSeek RMB input includes cache in OpenAI shape",
            "deepseek-v4-pro-ioa",
            TokenUsage(input_tokens=1_000_000, cache_read_tokens=500_000, output_tokens=1_000_000),
            True,
            4.5 + 0.15 + 27,
            True,
        ),
        (
            "USD public price uses fixed seven",
            "gpt-5.3-codex",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=500_000, reasoning_tokens=500_000),
            True,
            (0.875 + 0.0875 + 14) * 7,
            True,
        ),
        (
            "HY preserves reported amount",
            "hy-2.0",
            TokenUsage(input_tokens=1_000_000, cost_usd=0.001, cost_status="reported"),
            False,
            0.007,
            True,
        ),
        ("HY explicit free", "hy-2.0", TokenUsage(input_tokens=1_000_000, cost_status="reported"), False, 0, True),
        ("HY without reported amount is free", "hy-2.0", TokenUsage(input_tokens=1_000_000), False, 0, True),
        (
            "unknown model with reported amount is known",
            "unknown-model",
            TokenUsage(input_tokens=1_000_000, cost_usd=0.001, cost_status="reported"),
            False,
            0.007,
            True,
        ),
        (
            "unknown model without reported amount is unknown",
            "unknown-model",
            TokenUsage(input_tokens=1_000_000),
            False,
            0,
            False,
        ),
        ("total alone cannot determine input output", "glm-5.3", TokenUsage(total_tokens=1_000_000), False, 0, False),
        (
            "invalid inclusive cache",
            "gpt-5.4",
            TokenUsage(input_tokens=10, cache_read_tokens=11),
            True,
            0,
            False,
        ),
        (
            "inclusive usage without a prompt count prices its cache",
            "gpt-5.4",
            TokenUsage(cache_read_tokens=1_000_000),
            True,
            0.25 * 7,
            True,
        ),
        (
            "Kimi K3.1 Pro TokenHub RMB price",
            "kimi-k3.1-pro",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000, cache_write_tokens=1_000_000),
            False,
            13 + 68 + 1.3 + 13,
            True,
        ),
        (
            "MiMo V2.6 Pro RMB price",
            "mimo-v2.6-pro",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000, cache_read_tokens=1_000_000),
            False,
            3 + 6 + 0.025,
            True,
        ),
        (
            "custom-local uses vendor public price",
            "custom-local:deepseek-v4-flash",
            TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000),
            False,
            2 + 8,
            True,
        ),
        ("CodeBuddy Hy3 is free", "hy3-ioa", TokenUsage(input_tokens=1_000_000), False, 0, True),
        ("CodeBuddy Hy4 is free", "hy4std", TokenUsage(input_tokens=1_000_000, output_tokens=1_000_000), False, 0, True),
        (
            "Hy4 preview preserves reported amount",
            "hy4-preview-ioa",
            TokenUsage(input_tokens=1_000_000, cost_usd=0.001, cost_status="reported"),
            False,
            0.007,
            True,
        ),
        ("no model call", "", TokenUsage(), False, 0, True),
    ]
    for name, model, usage, inclusive, cny, known in cases:
        got = token_pricing.analytics_priced_usage(model, usage, inclusive)
        assert abs(got.cost_usd * AnalyticsUSDToCNY - cny) <= 1e-8, name
        assert (got.cost_status != "unknown") is known, name


def test_usage_input_includes_cache_follows_the_cli():
    cases = [
        ("codex", "gpt-5.5", True),
        ("openai", "o-series", True),
        ("codebuddy", "deepseek-v4.1-flash", True),
        (" CodeBuddy ", "claude-sonnet-4-6", True),
        ("claude-code", "claude-sonnet-4-6", False),
        ("claude-code", "gpt-5.5", False),
        ("opencode", "glm-5.3-flash", False),
        ("cursor", "grok-4.7", False),
        ("opencode", "gpt-5.4", True),
        ("", "gpt-5.4", True),
        ("", "claude-sonnet-4-6", False),
    ]
    for engine, model, want in cases:
        assert token_pricing.usage_input_includes_cache(engine, model) is want, (engine, model)


def test_schedule_usage_prices_routed_models():
    cases = [
        ("codex:gpt-5.5", 100_000, 10_000, 40_000, 4.34),
        (" CODEX:gpt-5.5 ", 100_000, 10_000, 40_000, 4.34),
        ("gpt-5.5", 100_000, 10_000, 40_000, 4.34),
        ("claude-code:claude-sonnet-4-6", 100_000, 10_000, 40_000, 3.234),
        ("claude-code:gpt-5.5", 100_000, 10_000, 40_000, 5.74),
        ("deepseek-v4.1-flash", 77_653, 246, 77_056, 0.00624424),
        ("codebuddy:deepseek-v4.1-flash", 77_653, 246, 77_056, 0.00624424),
        ("opencode:glm-5.3-flash", 100_000, 10_000, 40_000, 0.1172),
    ]
    for model, input_tokens, output_tokens, cache, want_cny in cases:
        usage = TokenUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache,
            total_tokens=input_tokens + output_tokens,
        )
        execution = ScheduleJobExecution()
        schedule_execution.record_execution_usage(execution, model, usage)
        assert execution.usage is not None
        assert execution.usage.cost_status == "estimated", model
        assert execution.cost_cny is not None
        assert abs(execution.cost_cny - want_cny) <= 1e-9, model
        assert usage.cost_status == "" and usage.cost_usd == 0


def test_schedule_usage_keeps_cache_only_reports():
    for usage in (
        TokenUsage(cache_read_tokens=40_000),
        TokenUsage(cache_write_tokens=40_000),
        TokenUsage(reasoning_tokens=10),
        TokenUsage(total_tokens=10),
    ):
        execution = ScheduleJobExecution()
        schedule_execution.record_execution_usage(execution, "claude-code:claude-sonnet-4-6", usage)
        assert execution.usage is not None
        assert execution.usage.cache_read_tokens == usage.cache_read_tokens
        assert execution.usage.cache_write_tokens == usage.cache_write_tokens
    for usage in (None, TokenUsage()):
        execution = ScheduleJobExecution()
        schedule_execution.record_execution_usage(execution, "codex:gpt-5.5", usage)
        assert execution.usage is None


def test_schedule_usage_prefers_reported_amount():
    for amount in (0, 0.12):
        usage = TokenUsage(
            input_tokens=100_000,
            output_tokens=10_000,
            cost_usd=amount,
            cost_status="reported",
        )
        execution = ScheduleJobExecution()
        schedule_execution.record_execution_usage(execution, "unrecognized-model", usage)
        assert execution.cost_cny is not None
        assert abs(execution.cost_cny - amount * AnalyticsUSDToCNY) <= 1e-10
        assert execution.usage is not None
        assert execution.usage.cost_status == "reported"


def test_schedule_job_helpers():
    assert schedule_execution.normalize_schedule_timeout_minutes(0) == 30
    assert schedule_execution.normalize_schedule_timeout_minutes(240) == 240
    with pytest.raises(DomainError, match="执行超时必须为 1–240 分钟"):
        schedule_execution.normalize_schedule_timeout_minutes(241)
    job = ScheduleJob(timeout_minutes=999)
    assert schedule_execution.schedule_job_execution_timeout(job).total_seconds() == 30 * 60
    assert schedule_execution.normalize_schedule_session_keep(0) == 50
    assert schedule_execution.normalize_schedule_session_keep(-1) == -1
    assert schedule_execution.normalize_schedule_session_keep(100) == 100
    with pytest.raises(DomainError, match="保留会话数只能是 10、50、100 或不限"):
        schedule_execution.normalize_schedule_session_keep(7)
    assert schedule_execution.schedule_job_session_keep_limit(ScheduleJob()) == 0
    fixed = ScheduleJob(skip_dispatch=True, session_mode="fixed")
    assert schedule_execution.schedule_job_uses_fixed_session(fixed)
    assert schedule_execution.schedule_job_session_keep_limit(fixed) == 0
    assert schedule_execution.schedule_job_session_keep_limit(ScheduleJob(skip_dispatch=True)) == 50
    assert schedule_execution.schedule_job_session_keep_limit(ScheduleJob(skip_dispatch=True, session_keep=-1)) == 0
    assert schedule_execution.schedule_job_kind(ScheduleJob(skip_dispatch=True)) == "assistant"
    assert schedule_execution.schedule_job_kind(ScheduleJob()) == "trigger"
    trace = schedule_execution.new_trace_id()
    assert len(trace) == 32
    assert schedule_execution.schedule_job_execution_id(trace) == "sjx-" + trace


def test_schedule_job_execution_helpers():
    execution = ScheduleJobExecution(
        job_name="Nightly",
        job_id="job-1",
        trace_id="abc",
        error="timeout",
        assistant_message="all good",
        runs=[schedule_execution_run("issue-1", "Fix login", "run-1")],
    )
    assert schedule_execution.schedule_job_execution_matches_search(execution, "")
    assert schedule_execution.schedule_job_execution_matches_search(execution, "nightly")
    assert schedule_execution.schedule_job_execution_matches_search(execution, "fix login")
    assert not schedule_execution.schedule_job_execution_matches_search(execution, "nothing")
    assert schedule_execution.schedule_job_execution_finished(ScheduleJobExecution(status="success"))
    assert not schedule_execution.schedule_job_execution_finished(ScheduleJobExecution(status="running"))
    assert not schedule_execution.schedule_job_execution_finished(ScheduleJobExecution(status=""))


def schedule_execution_run(issue_id: str, issue_title: str, run_id: str):
    from hhcortex.domain.models import ScheduleJobExecutionRun

    return ScheduleJobExecutionRun(issue_id=issue_id, issue_title=issue_title, run_id=run_id)


def test_shared_schedule_parameters():
    version = SharedScheduleVersion(
        name="巡检",
        prompt="{{params.days}} 天：{{ params.team }}；{{params.days}}",
        parameters=[
            ScheduleParameter(name="days", label="天数", type="integer", required=True, default="3"),
            ScheduleParameter(name="team", label="业务", type="string", required=True),
        ],
    )
    prompt, values = shared_schedule.render_shared_schedule_version(version, {"team": " {{params.days}} "})
    assert prompt == "3 天：{{params.days}}；3"
    assert values["days"] == "3"
    for bad in (
        {},
        {"team": "pay", "days": ""},
        {"team": "pay", "days": "1.5"},
        {"team": "pay", "unknown": "value"},
        {"team": "x" * 2001},
    ):
        with pytest.raises(DomainError):
            shared_schedule.render_shared_schedule_version(version, bad)
    for param in (
        ScheduleParameter(name="bad-name", label="Bad", type="string"),
        ScheduleParameter(name="x", type="string"),
        ScheduleParameter(name="x", label="X", type="secret"),
        ScheduleParameter(name="x", label="X", type="boolean", default="yes"),
        ScheduleParameter(name="x", label="X", type="number", default="NaN"),
    ):
        candidate = SharedScheduleVersion(name="X", prompt="Test", parameters=[param])
        with pytest.raises(DomainError):
            shared_schedule.validate_shared_schedule_version(candidate)
    duplicate = SharedScheduleVersion(
        name=version.name,
        prompt=version.prompt,
        parameters=[*version.parameters, version.parameters[0]],
    )
    with pytest.raises(DomainError):
        shared_schedule.validate_shared_schedule_version(duplicate)
    unknown = SharedScheduleVersion(name=version.name, prompt="{{params.missing}}", parameters=version.parameters)
    with pytest.raises(DomainError):
        shared_schedule.validate_shared_schedule_version(unknown)
    for typ, good, bad in (("boolean", "false", "yes"), ("number", "1.25", "+Inf")):
        param = ScheduleParameter(name="value", label="Value", type=typ, required=True)
        candidate = SharedScheduleVersion(name="X", prompt="{{params.value}}", parameters=[param])
        shared_schedule.render_shared_schedule_version(candidate, {"value": good})
        with pytest.raises(DomainError):
            shared_schedule.render_shared_schedule_version(candidate, {"value": bad})
    long_version = SharedScheduleVersion(
        name=version.name,
        prompt="{{params.team}}" * 10 + "说明" * 2000,
        parameters=version.parameters,
    )
    got, _ = shared_schedule.render_shared_schedule_version(long_version, {"team": "x" * 500})
    assert got == ("x" * 500) * 10 + "说明" * 2000


def test_shared_schedule_version_validate_prompt_length():
    shared_schedule.validate_shared_schedule_version(
        SharedScheduleVersion(name="巡检", prompt="提示" * 5000)
    )
    for version in (
        SharedScheduleVersion(name="巡检", prompt=" \n\t "),
        SharedScheduleVersion(name="巡检"),
        SharedScheduleVersion(name="  ", prompt="p"),
        SharedScheduleVersion(name="n" * 256, prompt="p" * 5000),
    ):
        with pytest.raises(DomainError):
            shared_schedule.validate_shared_schedule_version(version)
    shared_schedule.validate_shared_schedule_version(SharedScheduleVersion(name="n" * 255, prompt="p"))