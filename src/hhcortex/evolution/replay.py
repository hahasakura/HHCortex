"""Replay helpers for evolution scenarios."""

from __future__ import annotations

import dataclasses

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoGroupDiagnosis,
    EvoGroupHoldout,
    EvoGroupPinned,
    EvoGroupRegression,
    EvoOutcomeBlocked,
    EvoOutcomeChanged,
    EvoOutcomeFixed,
    EvoOutcomeRegressed,
    EvoOutcomeSame,
    EvoPrefDuration,
    EvoPrefTokens,
    EvoPrefTools,
)
from hhcortex.domain.evolution import is_evolution_replay
from hhcortex.domain.models import (
    EvoFinding,
    EvoReplay,
    EvoReplayMeasurements,
    EvoReplaySummary,
    RepositoryContext,
    Run,
)
from hhcortex.domain.run import run_repository_contexts

from ._common import SignalEvalLow, SignalSOPDetection, SignalSOPPreference, SignalUserFeedback, round1

MaxDiagnosisSamples = 2
MaxHoldoutSamples = 2
MaxRegressionSamples = 2
MaxPinnedSamples = 2

ReplayGoalTokenMinDropPct = 8.0
ReplayGoalToolMinDropPct = 10.0
ReplayGoalToolMinAbsDrop = 1.0
ReplayGoalDurationMinDropPct = 8.0


def run_score(run: Run) -> int:
    if run.status == "succeeded":
        for nr in (run.nodes or {}).values():
            if nr is not None and nr.rework_count > 0:
                return 1
        return 2
    if run.status in ("failed", "cancelled"):
        return 0
    return -1


def replay_waiting(run: Run) -> bool:
    if run.status == "waiting":
        return True
    for nr in (run.nodes or {}).values():
        if nr is not None and nr.status in ("waiting_approval", "pending_input"):
            return True
    return False


def outcome(source_score: int, replay_score: int) -> str:
    if replay_score > source_score:
        return EvoOutcomeFixed
    if replay_score < source_score:
        return EvoOutcomeRegressed
    return EvoOutcomeSame


def feedback_sample(run: Run, finding: EvoFinding) -> bool:
    if run_score(run) != 2:
        return False
    for sig in finding.signals or []:
        if sig.run_id == run.id and sig.kind in (
            SignalUserFeedback,
            SignalEvalLow,
            SignalSOPDetection,
            SignalSOPPreference,
        ):
            return True
    return False


def summarize(replays: list[EvoReplay]) -> EvoReplaySummary:
    return summarize_with_preferences(locale.CHINESE, replays, None)


def summarize_with_preferences(
    lang: str,
    replays: list[EvoReplay],
    preferences: list[str] | None,
) -> EvoReplaySummary:
    s = EvoReplaySummary(total=len(replays))
    fixable = 0
    for r in replays:
        if r.group in (EvoGroupDiagnosis, EvoGroupHoldout) and r.source_score < 2:
            fixable += 1
    for r in replays:
        if r.outcome == "":
            continue
        s.finished += 1
        if r.assertion_report is not None and r.assertion_report.configured and not r.assertion_report.all_passed:
            s.assertions_failed += 1
        if r.outcome == EvoOutcomeFixed:
            s.fixed += 1
        elif r.outcome == EvoOutcomeRegressed:
            s.regressed += 1
        elif r.outcome == EvoOutcomeBlocked:
            s.blocked += 1
        elif r.outcome == EvoOutcomeChanged:
            s.changed += 1
        else:
            s.unchanged += 1
    has_proc, proc_before, proc_after, proc_delta = evaluate_replay_process_score(replays)
    if has_proc:
        s.process_before = proc_before
        s.process_after = proc_after
        s.process_delta = proc_delta
    if s.total == 0:
        s.verdict = locale.text(lang, "没有可回放的样本", "No samples are available for replay.")
        return s
    if s.finished < s.total:
        s.verdict = locale.text(lang, "回放进行中 %d/%d", "Replays in progress (%d of %d complete).") % (
            s.finished,
            s.total,
        )
        return s
    judged = s.total - s.blocked
    same = s.unchanged + s.changed

    goal_metric = primary_efficiency_preference(preferences)
    has_goal, goal_before, goal_after, goal_delta_pct, goal_met = evaluate_replay_goal(replays, goal_metric)
    if has_goal:
        s.goal_metric = goal_metric
        s.goal_before = goal_before
        s.goal_after = goal_after
        s.goal_delta_pct = goal_delta_pct
        s.goal_met = goal_met
    goal_label, goal_cmp = format_goal_comparison(lang, goal_metric, goal_before, goal_after, goal_delta_pct)

    if s.assertions_failed > 0:
        s.passed = False
        s.verdict = locale.text(
            lang,
            "未通过（L2 结果验收拦截）：%d 个回放样本未通过配置的结果断言",
            "Failed result verification: %d replay samples did not meet the configured assertions.",
        ) % s.assertions_failed
    elif judged == 0:
        s.verdict = locale.text(
            lang,
            "全部回放被人工节点或异常阻塞，无法判定",
            "All replays were blocked by human steps or errors. No verdict is available.",
        )
    elif fixable == 0 and s.regressed == 0 and has_goal:
        if goal_met:
            s.passed = True
            s.verdict = locale.text(
                lang,
                "通过（P1 %s 达标）：%d 个回放无退化，%s",
                "Passed the primary %s target. No regressions in %d replays. %s.",
            ) % (goal_label, judged, goal_cmp)
        else:
            s.passed = False
            s.verdict = locale.text(
                lang,
                "未通过（P1 %s 未达标）：%d 个回放虽无退化，但 %s（未达到目标降幅）",
                "Missed the primary %s target. No regressions in %d replays. %s.",
            ) % (goal_label, judged, goal_cmp)
    elif fixable == 0 and s.regressed == 0 and s.changed > 0:
        s.passed = True
        s.verdict = locale.text(
            lang,
            "通过（反馈类问题）：%d 个回放按新正文改变了结论，%d 个结论不变，均未退化；"
            "请查看回放产出确认是否符合反馈后再发布",
            "Passed feedback replay: %d replay conclusions changed and %d stayed the same, "
            "with no regressions. Review the outputs against the feedback before release.",
        ) % (s.changed, s.unchanged)
    elif fixable == 0 and s.regressed == 0:
        s.passed = True
        s.verdict = locale.text(
            lang,
            "通过（反馈类问题）：%d 个回放均未退化，但结论也没有变化；请对比回放产出确认反馈已解决后再发布",
            "Passed feedback replay: no regressions or changes to the conclusions across %d replays. "
            "Review the outputs to confirm the feedback was addressed before release.",
        ) % judged
    elif fixable == 0:
        s.verdict = locale.text(
            lang,
            "未通过：反馈类问题的回放出现 %d 个退化",
            "Failed feedback replay: %d regressions.",
        ) % s.regressed
    elif s.fixed >= 1 and s.regressed <= 1 and s.fixed > s.regressed:
        s.passed = True
        s.verdict = locale.text(
            lang,
            "通过：修好 %d，回归 %d，持平 %d",
            "Passed: %d fixed, %d regressed, %d unchanged.",
        ) % (s.fixed, s.regressed, same)
        if has_goal:
            s.verdict += locale.text(lang, "；P1 %s：%s", " Primary goal (%s): %s.") % (goal_label, goal_cmp)
    elif s.fixed == 0:
        s.verdict = locale.text(
            lang,
            "未通过：没有修好任何失败样本（回归 %d，持平 %d）",
            "Failed to fix a failing sample (%d regressed, %d unchanged).",
        ) % (s.regressed, same)
        if has_goal:
            s.verdict += locale.text(lang, "；P1 %s：%s", " Primary goal (%s): %s.") % (goal_label, goal_cmp)
    else:
        s.verdict = locale.text(
            lang,
            "未通过：修好 %d，回归 %d",
            "Failed: %d fixed, %d regressed.",
        ) % (s.fixed, s.regressed)
    if s.process_delta != 0 and s.assertions_failed == 0 and judged > 0:
        sign = "+" if s.process_delta > 0 else ""
        s.verdict += locale.text(
            lang,
            "；过程分 %.0f → %.0f（%s%.1f）",
            " Process score: %.0f to %.0f (%s%.1f).",
        ) % (s.process_before, s.process_after, sign, s.process_delta)
    if s.blocked > 0:
        s.verdict += locale.text(lang, "；%d 个样本被阻塞", " %d samples were blocked.") % s.blocked
    return s


def evaluate_replay_process_score(replays: list[EvoReplay]) -> tuple[bool, float, float, float]:
    sum_before = 0.0
    sum_after = 0.0
    count = 0
    for r in replays:
        if r.outcome == "" or r.outcome == EvoOutcomeBlocked:
            continue
        if r.source_process_score is None or r.replay_process_score is None:
            continue
        sum_before += float(r.source_process_score.score)
        sum_after += float(r.replay_process_score.score)
        count += 1
    if count == 0:
        return False, 0.0, 0.0, 0.0
    before = round1(sum_before / count)
    after = round1(sum_after / count)
    delta = round1(after - before)
    return True, before, after, delta


def primary_efficiency_preference(preferences: list[str] | None) -> str:
    if not preferences:
        return ""
    p1 = preferences[0].strip().lower()
    if p1 in (EvoPrefTokens, EvoPrefTools, EvoPrefDuration):
        return p1
    return ""


def measurement_value(m: EvoReplayMeasurements | None, metric: str) -> tuple[float, bool]:
    if m is None:
        return 0.0, False
    if metric == EvoPrefTokens:
        if m.tokens is not None and m.tokens > 0:
            return float(m.tokens), True
    elif metric == EvoPrefTools:
        if m.tool_calls is not None and m.tool_calls >= 0:
            return float(m.tool_calls), True
    elif metric == EvoPrefDuration and m.execution_ms is not None and m.execution_ms > 0:
        return float(m.execution_ms) / 1000.0, True
    return 0.0, False


def evaluate_replay_goal(
    replays: list[EvoReplay], metric: str
) -> tuple[bool, float, float, float, bool]:
    if metric == "":
        return False, 0.0, 0.0, 0.0, False
    sum_before = 0.0
    sum_after = 0.0
    count = 0
    for r in replays:
        if r.outcome == "" or r.outcome == EvoOutcomeBlocked:
            continue
        sb, ok_b = measurement_value(r.source_measurements, metric)
        sa, ok_a = measurement_value(r.replay_measurements, metric)
        if not ok_b or not ok_a:
            continue
        sum_before += sb
        sum_after += sa
        count += 1
    if count == 0 or sum_before <= 0:
        return False, 0.0, 0.0, 0.0, False
    before = round1(sum_before / count)
    after = round1(sum_after / count)
    delta_pct = round1(((sum_after - sum_before) / sum_before) * 100.0)
    met = False
    if metric == EvoPrefTokens:
        met = delta_pct <= -ReplayGoalTokenMinDropPct
    elif metric == EvoPrefTools:
        met = delta_pct <= -ReplayGoalToolMinDropPct or (before - after) >= ReplayGoalToolMinAbsDrop
    elif metric == EvoPrefDuration:
        met = delta_pct <= -ReplayGoalDurationMinDropPct
    return True, before, after, delta_pct, met


def format_goal_comparison(
    lang: str, metric: str, before: float, after: float, delta_pct: float
) -> tuple[str, str]:
    sign = "+" if delta_pct > 0 else ""
    if metric == EvoPrefTokens:
        return (
            locale.text(lang, "省 Token", "token reduction"),
            locale.text(
                lang,
                "平均 Token %.0f → %.0f（%s%.1f%%）",
                "Average tokens: %.0f to %.0f (%s%.1f%%)",
            )
            % (before, after, sign, delta_pct),
        )
    if metric == EvoPrefTools:
        return (
            locale.text(lang, "少工具调用", "tool call reduction"),
            locale.text(
                lang,
                "平均工具调用 %.1f → %.1f 次（%s%.1f%%）",
                "Average tool calls: %.1f to %.1f (%s%.1f%%)",
            )
            % (before, after, sign, delta_pct),
        )
    if metric == EvoPrefDuration:
        return (
            locale.text(lang, "降耗时", "duration reduction"),
            locale.text(
                lang,
                "平均耗时 %.1fs → %.1fs（%s%.1f%%）",
                "Average duration: %.1fs to %.1fs (%s%.1f%%)",
            )
            % (before, after, sign, delta_pct),
        )
    return "", ""


@dataclasses.dataclass
class SamplePlan:
    group: str = ""
    run: Run = dataclasses.field(default_factory=Run)


def plan_samples(
    failing: list[Run],
    succeeded: list[Run],
    pinned: list[Run],
) -> list[SamplePlan]:
    used: dict[str, bool] = {}
    out: list[SamplePlan] = []

    def take(group: str, runs: list[Run], n: int) -> None:
        count = 0
        for run in runs:
            if count >= n:
                return
            if (
                run.id == ""
                or used.get(run.id)
                or is_evolution_replay(run.execution_context)
                or (run.workflow_id or "").strip() == ""
            ):
                continue
            used[run.id] = True
            out.append(SamplePlan(group=group, run=run))
            count += 1

    take(EvoGroupDiagnosis, failing, MaxDiagnosisSamples)
    take(EvoGroupHoldout, failing, MaxHoldoutSamples)
    take(EvoGroupPinned, pinned, MaxPinnedSamples)
    take(EvoGroupRegression, succeeded, MaxRegressionSamples)
    return out


def replay_repositories(source: Run, replay_id: str) -> list[RepositoryContext]:
    repos = run_repository_contexts(source)
    out: list[RepositoryContext] = []
    for rc in repos:
        if (
            (rc.repository_id or "").strip() == ""
            and (rc.clone_url or "").strip() == ""
            and (rc.local_path or "").strip() == ""
        ):
            continue
        rc = dataclasses.replace(rc)
        rc.workspace_dir = ""
        rc.integrate_branch = ""
        rc.require_existing_work_branch = False
        rc.create_new_work_branch = False
        if rc.read_only:
            rc.work_branch = ""
        else:
            rc.work_branch = "evo/" + replay_id
        if (rc.base_branch or "").strip() == "":
            rc.base_branch = rc.default_branch
        out.append(rc)
    return out


RunScore = run_score
ReplayWaiting = replay_waiting
Outcome = outcome
FeedbackSample = feedback_sample
Summarize = summarize
SummarizeWithPreferences = summarize_with_preferences
PlanSamples = plan_samples
ReplayRepositories = replay_repositories