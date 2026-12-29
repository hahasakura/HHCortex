"""Layer 1 deterministic process scorer."""

from __future__ import annotations

import datetime as dt
import math

from hhcortex import locale
from hhcortex.domain._util import go_quote
from hhcortex.domain.constants import EvoScorerVersion
from hhcortex.domain.evolution import is_evolution_replay, trim_evo_text
from hhcortex.domain.models import (
    EvoProposal,
    EvoRunProcessScore,
    EvoScoreDeduction,
    EvoSOPAssertion,
    EvoSOPMetrics,
    EvoSOPPolicy,
    EvoSOPScoreBaseline,
    EvoSOPVersionPoint,
    Run,
    WorkflowDefinition,
)

from ._common import as_utc, first_text, go_round, round1, round4, utc_now
from .assertions import (
    active_sop_assertions,
    evaluate_run_assertions,
    find_run_artifact,
    node_display_name,
    sorted_run_node_ids,
)
from .replay import run_score as RunScore
from .sop_metrics import (
    format_sop_version,
    normalize_sop_batch_size,
    run_duration_ms,
    run_tokens,
    run_tool_calls,
)
from .trace_evidence import build_tool_trace_summary

MinBaselineCleanRuns = 3
MaxBaselineAnchorRuns = 10

baselineNeutralLatency = 12
baselineNeutralTools = 12
baselineNeutralTokens = 8
baselineAnchorScore = 77
maxScoreControl = 25
maxScoreLatency = 20
maxScoreTools = 20
maxScoreTokens = 15
maxScoreRecovery = 10
maxScoreDelivery = 10
maxFailedProcessScore = 20
maxReworkedProcessScore = 72


def _median_float64(vals: list[float]) -> float:
    if not vals:
        return 0.0
    cp = sorted(vals)
    mid = len(cp) // 2
    if len(cp) % 2 == 1:
        return cp[mid]
    return (cp[mid - 1] + cp[mid]) / 2.0


def compute_sop_score_baseline(runs: list[Run], batch_size: int) -> EvoSOPScoreBaseline:
    clean: list[Run] = []
    for r in runs:
        if is_evolution_replay(r.execution_context):
            continue
        if RunScore(r) == 2:
            clean.append(r)
    clean.sort(key=lambda r: (as_utc(r.created_at) or dt.datetime.min, r.id))
    window = normalize_sop_batch_size(batch_size)
    window = min(window, MaxBaselineAnchorRuns)
    window = max(window, MinBaselineCleanRuns)
    if len(clean) > window:
        clean = clean[:window]
    b = EvoSOPScoreBaseline(
        scorer_version=EvoScorerVersion,
        sample_runs=len(clean),
        baseline_ready=len(clean) >= MinBaselineCleanRuns,
        baseline_score=baselineAnchorScore,
    )
    if not clean:
        return b
    tokens: list[float] = []
    tools: list[float] = []
    durs: list[float] = []
    frozen_at: dt.datetime | None = None
    for r in clean:
        t = run_tokens(r)
        if t > 0:
            tokens.append(float(t))
        tc = run_tool_calls(r)
        if tc > 0:
            tools.append(float(tc))
        d = run_duration_ms(r)
        if d > 0:
            durs.append(float(d) / 1000.0)
        created = as_utc(r.created_at)
        if created is not None and (frozen_at is None or created > frozen_at):
            frozen_at = created
    if tokens:
        b.median_tokens = int(go_round(_median_float64(tokens)))
    if tools:
        b.median_tools = round1(_median_float64(tools))
    if durs:
        b.median_duration_sec = round1(_median_float64(durs))
    if b.baseline_ready:
        if frozen_at is None:
            frozen_at = utc_now()
        b.frozen_at = frozen_at
    return b


def effective_sop_score_baseline(policy: EvoSOPPolicy, runs: list[Run]) -> EvoSOPScoreBaseline:
    sb = policy.score_baseline
    if (
        sb is not None
        and sb.baseline_ready
        and sb.scorer_version == EvoScorerVersion
        and (sb.median_tokens > 0 or sb.median_tools > 0 or sb.median_duration_sec > 0)
    ):
        cp = EvoSOPScoreBaseline(**{f.name: getattr(sb, f.name) for f in sb.__dataclass_fields__.values()})
        if cp.baseline_score <= 0:
            cp.baseline_score = baselineAnchorScore
        return cp
    return compute_sop_score_baseline(runs, policy.batch_size)


def relative_dim_score(
    val: float,
    base: float,
    neutral_pts: int,
    max_pts: int,
    full_gain_drop: float,
    full_loss_rise: float,
) -> tuple[int, int]:
    if val <= 0 or base <= 0:
        return neutral_pts, 0
    ratio = val / base
    if ratio <= 1.0:
        drop = 1.0 - ratio
        frac = min(1.0, drop / full_gain_drop)
        raw = float(neutral_pts) + frac * float(max_pts - neutral_pts)
    else:
        rise = ratio - 1.0
        frac = min(1.0, rise / full_loss_rise)
        raw = float(neutral_pts) * (1.0 - frac)
    pts = int(go_round(raw))
    pts = max(pts, 0)
    pts = min(pts, max_pts)
    return pts, pts - neutral_pts


def normalize_error_sig(msg: str) -> str:
    s = (msg or "").strip().lower()
    s = " ".join(s.split())
    if len(s) > 80:
        s = s[:80]
    return s


def format_compact_tokens(v: int) -> str:
    if v >= 1_000_000:
        return "%.2fM" % (float(v) / 1_000_000.0)
    if v >= 1_000:
        return "%.1fk" % (float(v) / 1_000.0)
    return str(v)


def _first_non_empty_string(*vals: str) -> str:
    for v in vals:
        s = (v or "").strip()
        if s != "":
            return s
    return ""


def missing_declared_artifacts(run: Run) -> list[str]:
    declared: dict[str, bool] = {}
    for n in run.workflow_snapshot.nodes or []:
        for out in n.artifact_outputs or []:
            name = (getattr(out, "path", "") or "").strip()
            if name == "":
                name = (getattr(out, "name", "") or "").strip()
            if name != "":
                declared[name] = True
    if not declared:
        return []
    missing: list[str] = []
    for want in declared:
        _, found = find_run_artifact(run, want)
        if not found:
            missing.append(want)
    missing.sort()
    return missing


def score_run_process(run: Run, baseline: EvoSOPScoreBaseline | None) -> EvoRunProcessScore:
    lang = run.execution_context.language or locale.CHINESE
    rs = RunScore(run)
    ready = baseline is not None and baseline.baseline_ready
    out = EvoRunProcessScore(
        scorer_version=EvoScorerVersion,
        baseline_ready=ready,
        dimensions={},
    )
    deductions: list[EvoScoreDeduction] = []

    def add_ded(
        dim: str, label: str, delta: int, reason: str, node_id: str = "", ev_ref: str = ""
    ) -> None:
        if delta == 0 and reason == "":
            return
        deductions.append(
            EvoScoreDeduction(
                dimension=dim,
                label=label,
                delta=delta,
                reason=reason,
                run_id=run.id,
                node_id=node_id,
                event_ref=ev_ref,
            )
        )

    control_pts = maxScoreControl
    if rs <= 0:
        control_pts = 4
        ded_reason = locale.text(
            lang,
            "运行终态为 %s，扣 %d 分",
            "Run ended with status %s, minus %d points.",
        ) % (
            _first_non_empty_string(run.status, "failed"),
            maxScoreControl - control_pts,
        )
        add_ded(
            "control",
            locale.text(lang, "运行失败", "Run failed"),
            -(maxScoreControl - control_pts),
            ded_reason,
            "",
            "run.status",
        )
    else:
        for node_id in sorted_run_node_ids(run):
            nr = (run.nodes or {}).get(node_id)
            if nr is None:
                continue
            if nr.rework_count > 0:
                pen = min(16, nr.rework_count * 8)
                control_pts -= pen
                node_name = node_display_name(run, node_id)
                node_arg = go_quote(node_name) if lang == locale.ENGLISH else node_name
                reason = locale.text(
                    lang,
                    "节点「%s」返工 %d 次，扣 %d 分",
                    "Node %s needed %d reworks, minus %d points.",
                ) % (node_arg, nr.rework_count, pen)
                add_ded(
                    "control",
                    locale.text(lang, "返工", "Rework"),
                    -pen,
                    reason,
                    node_id,
                    f"node:{node_id}:rework={nr.rework_count}",
                )
            retries = (nr.attempt or 0) - 1 - (nr.rework_count or 0)
            if retries > 0:
                pen = min(10, retries * 5)
                control_pts -= pen
                node_name = node_display_name(run, node_id)
                node_arg = go_quote(node_name) if lang == locale.ENGLISH else node_name
                reason = locale.text(
                    lang,
                    "节点「%s」重试 %d 次，扣 %d 分",
                    "Node %s needed %d retries, minus %d points.",
                ) % (node_arg, retries, pen)
                add_ded(
                    "control",
                    locale.text(lang, "重试", "Retry"),
                    -pen,
                    reason,
                    node_id,
                    f"node:{node_id}:attempt={nr.attempt}",
                )
        control_pts = max(control_pts, 0)

    latency_pts = 0
    if rs > 0:
        dur_sec = float(run_duration_ms(run)) / 1000.0
        if ready and baseline.median_duration_sec > 0 and dur_sec > 0:
            pts, delta = relative_dim_score(
                dur_sec, baseline.median_duration_sec, baselineNeutralLatency, maxScoreLatency, 0.45, 1.0
            )
            latency_pts = pts
            if delta != 0:
                pct_val = int(
                    go_round(
                        abs(dur_sec - baseline.median_duration_sec) / baseline.median_duration_sec * 100
                    )
                )
                if delta > 0:
                    reason = locale.text(
                        lang,
                        "耗时 %.1fs（较基线 %.1fs 降 %d%%），加 %d 分",
                        "Duration %.1fs (baseline %.1fs), down %d%%, plus %d points.",
                    ) % (dur_sec, baseline.median_duration_sec, pct_val, delta)
                    add_ded(
                        "latency",
                        locale.text(lang, "提速", "Faster execution"),
                        delta,
                        reason,
                        "",
                        "timing.executionMs",
                    )
                else:
                    reason = locale.text(
                        lang,
                        "耗时 %.1fs（较基线 %.1fs 增 %d%%），扣 %d 分",
                        "Duration %.1fs (baseline %.1fs), up %d%%, minus %d points.",
                    ) % (dur_sec, baseline.median_duration_sec, pct_val, -delta)
                    add_ded(
                        "latency",
                        locale.text(lang, "变慢", "Slower execution"),
                        delta,
                        reason,
                        "",
                        "timing.executionMs",
                    )
        else:
            latency_pts = baselineNeutralLatency

    tools_pts = 0
    trace = build_tool_trace_summary(run.telemetry or [], "")
    if rs > 0:
        tools = float(run_tool_calls(run))
        if ready and baseline.median_tools > 0 and tools > 0:
            pts, delta = relative_dim_score(
                tools, baseline.median_tools, baselineNeutralTools, maxScoreTools, 0.45, 1.0
            )
            tools_pts = pts
            if delta != 0:
                pct_val = int(
                    go_round(abs(tools - baseline.median_tools) / baseline.median_tools * 100)
                )
                if delta > 0:
                    reason = locale.text(
                        lang,
                        "工具调用 %.0f 次（较基线 %.1f 次降 %d%%），加 %d 分",
                        "%.0f tool calls (baseline %.1f), down %d%%, plus %d points.",
                    ) % (tools, baseline.median_tools, pct_val, delta)
                    add_ded(
                        "tools",
                        locale.text(lang, "少工具", "Fewer tool calls"),
                        delta,
                        reason,
                        "",
                        "run.toolCalls",
                    )
                else:
                    reason = locale.text(
                        lang,
                        "工具调用 %.0f 次（较基线 %.1f 次增 %d%%），扣 %d 分",
                        "%.0f tool calls (baseline %.1f), up %d%%, minus %d points.",
                    ) % (tools, baseline.median_tools, pct_val, -delta)
                    add_ded(
                        "tools",
                        locale.text(lang, "多工具", "More tool calls"),
                        delta,
                        reason,
                        "",
                        "run.toolCalls",
                    )
        else:
            tools_pts = baselineNeutralTools
        if trace is not None:
            if trace.duplicate_calls > 0:
                pen = min(8, trace.duplicate_calls * 2)
                tools_pts -= pen
                reason = locale.text(
                    lang,
                    "重复工具调用 %d 次，扣 %d 分",
                    "%d duplicate tool calls, minus %d points.",
                ) % (trace.duplicate_calls, pen)
                ev_ref = "tool.duplicate"
                if trace.duplicates:
                    reason = locale.text(
                        lang,
                        "重复工具调用（%s），扣 %d 分",
                        "Duplicate tool calls (%s), minus %d points.",
                    ) % (trace.duplicates[0], pen)
                    ev_ref = trace.duplicates[0]
                add_ded(
                    "tools",
                    locale.text(lang, "重复调用", "Duplicate calls"),
                    -pen,
                    reason,
                    "",
                    ev_ref,
                )
            if trace.failed_calls > 0:
                pen = min(9, trace.failed_calls * 3)
                tools_pts -= pen
                reason = locale.text(
                    lang,
                    "工具调用失败 %d 次，扣 %d 分",
                    "%d failed tool calls, minus %d points.",
                ) % (trace.failed_calls, pen)
                ev_ref = "tool.failed"
                if trace.failures:
                    reason = locale.text(
                        lang,
                        "工具失败（%s），扣 %d 分",
                        "Tool call failed (%s), minus %d points.",
                    ) % (trace.failures[0], pen)
                    ev_ref = trace.failures[0]
                add_ded(
                    "tools",
                    locale.text(lang, "工具报错", "Tool errors"),
                    -pen,
                    reason,
                    "",
                    ev_ref,
                )
        tools_pts = max(tools_pts, 0)

    tokens_pts = 0
    if rs > 0:
        tok = float(run_tokens(run))
        if ready and baseline.median_tokens > 0 and tok > 0:
            pts, delta = relative_dim_score(
                tok,
                float(baseline.median_tokens),
                baselineNeutralTokens,
                maxScoreTokens,
                0.40,
                1.0,
            )
            tokens_pts = pts
            if delta != 0:
                pct_val = int(
                    go_round(
                        abs(tok - float(baseline.median_tokens))
                        / float(baseline.median_tokens)
                        * 100
                    )
                )
                if delta > 0:
                    reason = locale.text(
                        lang,
                        "Token %s（较基线 %s 降 %d%%），加 %d 分",
                        "%s tokens (baseline %s), down %d%%, plus %d points.",
                    ) % (
                        format_compact_tokens(int(tok)),
                        format_compact_tokens(baseline.median_tokens),
                        pct_val,
                        delta,
                    )
                    add_ded(
                        "tokens",
                        locale.text(lang, "省 Token", "Fewer tokens"),
                        delta,
                        reason,
                        "",
                        "run.usage",
                    )
                else:
                    reason = locale.text(
                        lang,
                        "Token %s（较基线 %s 增 %d%%），扣 %d 分",
                        "%s tokens (baseline %s), up %d%%, minus %d points.",
                    ) % (
                        format_compact_tokens(int(tok)),
                        format_compact_tokens(baseline.median_tokens),
                        pct_val,
                        -delta,
                    )
                    add_ded(
                        "tokens",
                        locale.text(lang, "耗 Token", "More tokens"),
                        delta,
                        reason,
                        "",
                        "run.usage",
                    )
        else:
            tokens_pts = baselineNeutralTokens

    recovery_pts = maxScoreRecovery
    if rs <= 0:
        recovery_pts = 2
    else:
        err_counts: dict[str, int] = {}
        for ev in run.telemetry or []:
            if ev.error is not None and (ev.error.message or "").strip() != "":
                sig = normalize_error_sig(ev.error.message)
                err_counts[sig] = err_counts.get(sig, 0) + 1
        for node_id in sorted_run_node_ids(run):
            nr = (run.nodes or {}).get(node_id)
            if nr is None:
                continue
            if (nr.error or "").strip() != "":
                sig = normalize_error_sig(nr.error)
                err_counts[sig] = err_counts.get(sig, 0) + 1
            if nr.gate_result is not None and nr.gate_result.decision in ("fail", "rework"):
                pen = 3
                recovery_pts -= pen
                node_name = node_display_name(run, node_id)
                node_arg = go_quote(node_name) if lang == locale.ENGLISH else node_name
                reason = locale.text(
                    lang,
                    "节点「%s」门禁结论为 %s，扣 %d 分",
                    "Node %s gate result was %s, minus %d points.",
                ) % (node_arg, nr.gate_result.decision, pen)
                add_ded(
                    "recovery",
                    locale.text(lang, "门禁未过", "Gate failed"),
                    -pen,
                    reason,
                    node_id,
                    f"node:{node_id}:gate",
                )
        repeat_errs = sorted(sig for sig, c in err_counts.items() if c >= 2)
        for sig in repeat_errs:
            c = err_counts[sig]
            pen = min(6, (c - 1) * 3)
            recovery_pts -= pen
            reason = locale.text(
                lang,
                "相同错误重复 %d 次（%s），扣 %d 分",
                "The same error occurred %d times (%s), minus %d points.",
            ) % (c, trim_evo_text(sig, 48), pen)
            add_ded(
                "recovery",
                locale.text(lang, "重复错误", "Repeated errors"),
                -pen,
                reason,
                "",
                "telemetry.error",
            )
        recovery_pts = max(recovery_pts, 0)

    delivery_pts = maxScoreDelivery
    if rs <= 0:
        delivery_pts = 0
    else:
        missing = missing_declared_artifacts(run)
        if missing:
            pen = min(maxScoreDelivery, len(missing) * 5)
            delivery_pts -= pen
            reason = locale.text(
                lang,
                "缺少声明产物 %s，扣 %d 分",
                "Missing declared artifacts: %s, minus %d points.",
            ) % (locale.text(lang, "、", ", ").join(missing), pen)
            add_ded(
                "delivery",
                locale.text(lang, "缺产物", "Missing artifacts"),
                -pen,
                reason,
                "",
                "run.artifacts",
            )

    out.dimensions["control"] = control_pts
    out.dimensions["latency"] = latency_pts
    out.dimensions["tools"] = tools_pts
    out.dimensions["tokens"] = tokens_pts
    out.dimensions["recovery"] = recovery_pts
    out.dimensions["delivery"] = delivery_pts
    total = control_pts + latency_pts + tools_pts + tokens_pts + recovery_pts + delivery_pts
    if rs == 0:
        total = min(total, maxFailedProcessScore)
    elif rs == 1:
        total = min(total, maxReworkedProcessScore)
    total = max(total, 0)
    total = min(total, 100)
    out.score = total

    deductions.sort(key=lambda d: (0 if d.delta < 0 else 1, -abs(d.delta), d.dimension))
    if len(deductions) > 12:
        deductions = deductions[:12]
    out.deductions = deductions
    return out


def summarize_sop_runs_with_scorer(
    runs: list[Run],
    baseline: EvoSOPScoreBaseline | None,
    assertions: list[EvoSOPAssertion] | None,
) -> EvoSOPMetrics:
    m = EvoSOPMetrics()
    total_dur_ms = 0
    dur_runs = 0
    score_sum = 0
    latest_trace: list[EvoScoreDeduction] = []
    active_assertions = active_sop_assertions(assertions)
    for run in runs:
        rs = RunScore(run)
        if rs < 0:
            continue
        m.runs += 1
        if rs == 2:
            m.clean_count += 1
        m.total_tokens += run_tokens(run)
        m.total_tools += run_tool_calls(run)
        d = run_duration_ms(run)
        if d > 0:
            total_dur_ms += d
            dur_runs += 1
        ps = score_run_process(run, baseline)
        score_sum += ps.score
        if not latest_trace and ps.deductions:
            latest_trace = ps.deductions
        if active_assertions:
            rep = evaluate_run_assertions(run, active_assertions)
            if rep.configured:
                m.assertion_checked += 1
                if rep.all_passed:
                    m.assertion_passed += 1
    if m.runs == 0:
        return m
    m.avg_tokens = m.total_tokens // m.runs
    m.avg_tools = round1(float(m.total_tools) / float(m.runs))
    if dur_runs > 0:
        m.avg_duration = round1(float(total_dur_ms) / float(dur_runs) / 1000.0)
    m.clean_rate = round4(float(m.clean_count) / float(m.runs))
    m.score = int(go_round(float(score_sum) / float(m.runs)))
    m.scored_runs = m.runs
    m.score_source = "process_v1"
    m.scorer_version = EvoScorerVersion
    if baseline is not None:
        m.baseline_ready = baseline.baseline_ready
        if baseline.baseline_ready and baseline.baseline_score > 0:
            m.baseline_score = baseline.baseline_score
    if m.assertion_checked > 0:
        m.assertion_pass_rate = round4(float(m.assertion_passed) / float(m.assertion_checked))
    if len(latest_trace) > 6:
        latest_trace = latest_trace[:6]
    m.deductions = latest_trace
    return m


def build_sop_versions_with_scorer(
    wf: WorkflowDefinition,
    runs: list[Run],
    baseline: EvoSOPScoreBaseline | None,
    assertions: list[EvoSOPAssertion] | None,
    batch_size: int,
) -> list[EvoSOPVersionPoint]:
    batch_size = normalize_sop_batch_size(batch_size)
    current_ver = wf.version
    if current_ver <= 0:
        current_ver = 1
    by_ver: dict[int, list[Run]] = {}
    for run in runs:
        if RunScore(run) < 0:
            continue
        ver = run.workflow_snapshot.version
        if ver <= 0:
            ver = 1
        by_ver.setdefault(ver, []).append(run)
    if current_ver not in by_ver:
        by_ver[current_ver] = []
    vers = sorted(by_ver.keys())
    if len(vers) > 12:
        vers = vers[-12:]
    points: list[EvoSOPVersionPoint] = []
    for v in vers:
        group = list(by_ver[v])
        group.sort(key=lambda r: as_utc(r.created_at) or dt.datetime.min, reverse=True)
        if len(group) > batch_size:
            group = group[:batch_size]
        points.append(
            EvoSOPVersionPoint(
                version=format_sop_version(v),
                current=v == current_ver,
                metrics=summarize_sop_runs_with_scorer(group, baseline, assertions),
            )
        )
    return points


ComputeSOPScoreBaseline = compute_sop_score_baseline
EffectiveSOPScoreBaseline = effective_sop_score_baseline
ScoreRunProcess = score_run_process
SummarizeSOPRunsWithScorer = summarize_sop_runs_with_scorer
BuildSOPVersionsWithScorer = build_sop_versions_with_scorer
relativeDimScore = relative_dim_score
medianFloat64 = _median_float64
sortedRunNodeIDs = sorted_run_node_ids
nodeDisplayName = node_display_name
missingDeclaredArtifacts = missing_declared_artifacts
normalizeErrorSig = normalize_error_sig
formatCompactTokens = format_compact_tokens
firstNonEmptyString = _first_non_empty_string
_ = math
_ = first_text
_ = EvoProposal