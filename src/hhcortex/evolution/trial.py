"""Canary trial and post-release watch helpers."""

from __future__ import annotations

import dataclasses
import datetime as dt
import math

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoCanaryFailed,
    EvoCanaryPassed,
    EvoCanaryRunning,
    EvoPrefDuration,
    EvoPrefTokens,
    EvoPrefTools,
    EvoWatchDegraded,
    EvoWatchEnded,
    EvoWatchHealthy,
    EvoWatchWatching,
)
from hhcortex.domain.models import EvoArmStats, EvoCanary, EvoWatch, NodeRun, Run

from ._common import go_round, pct, round1
from .replay import format_goal_comparison, primary_efficiency_preference

DefaultCanaryPercent = 50
DefaultCanaryMinRuns = 5
MinCanaryPercent = 10
MaxCanaryPercent = 90
MaxCanaryMinRuns = 50

CanaryEarlyStopRuns = 3
CanaryEarlyStopProb = 0.95
CanaryFailProb = 0.8
CanaryGoalTokenMinDropPct = 5.0
CanaryGoalToolMinDropPct = 5.0
CanaryGoalToolMinAbsDrop = 0.8
CanaryGoalDurationMinDropPct = 5.0

DefaultWatchMinRuns = 5
WatchDegradeProb = 0.9
WatchMinBaseline = 3
WatchBaselineRuns = 30
WatchBaselineDays = 30
WatchMaxAge = dt.timedelta(days=14)
WatchStaleAge = dt.timedelta(days=30)
TrialRunScanLimit = 200
watchHealthyFactor = 2


def canary_bucket(run_id: str, proposal_id: str) -> int:
    h = 2166136261
    for byte in (run_id + "|" + proposal_id).encode("utf-8"):
        h ^= byte
        h = (h * 16777619) & 0xFFFFFFFF
    return h % 100


def clamp_canary(percent: int, min_runs: int) -> tuple[int, int]:
    if percent <= 0:
        percent = DefaultCanaryPercent
    percent = min(max(percent, MinCanaryPercent), MaxCanaryPercent)
    if min_runs <= 0:
        min_runs = DefaultCanaryMinRuns
    min_runs = min(max(min_runs, CanaryEarlyStopRuns), MaxCanaryMinRuns)
    return percent, min_runs


def asset_run_score(run: Run, nodes: dict[str, bool] | set[str]) -> tuple[int, bool]:
    if run.status not in ("succeeded", "failed"):
        return 0, False
    node_map = run.nodes or {}
    ran = False
    reworked = False
    for node_id in nodes:
        nr: NodeRun | None = node_map.get(node_id)
        if nr is None:
            continue
        if nr.status == "failed":
            return 0, True
        if nr.status == "succeeded":
            ran = True
            if nr.rework_count > 0:
                reworked = True
    if not ran:
        return 0, False
    if reworked:
        return 1, True
    return 2, True


def add_score(stats: EvoArmStats, score: int) -> None:
    stats.runs += 1
    if score == 2:
        stats.clean += 1
    elif score == 1:
        stats.reworked += 1
    else:
        stats.failed += 1
    stats.rate = float(stats.clean) / float(stats.runs)


@dataclasses.dataclass
class ArmMetricAcc:
    token_runs: int = 0
    total_tokens: int = 0
    tool_runs: int = 0
    total_tools: int = 0
    dur_runs: int = 0
    total_dur_ms: int = 0

    def add(self, tokens: int, tools: int, dur_ms: int) -> None:
        if tokens > 0:
            self.token_runs += 1
            self.total_tokens += tokens
        if tools > 0 or (tools == 0 and (tokens > 0 or dur_ms > 0)):
            self.tool_runs += 1
            self.total_tools += tools
        if dur_ms > 0:
            self.dur_runs += 1
            self.total_dur_ms += dur_ms

    def apply(self, stats: EvoArmStats) -> None:
        if self.token_runs > 0:
            stats.avg_tokens = int(go_round(float(self.total_tokens) / float(self.token_runs)))
        if self.tool_runs > 0:
            stats.avg_tools = round1(float(self.total_tools) / float(self.tool_runs))
        if self.dur_runs > 0:
            stats.avg_duration = round1(float(self.total_dur_ms) / float(self.dur_runs) / 1000.0)


def lbeta(a: float, b: float) -> float:
    la = math.lgamma(a)
    lb = math.lgamma(b)
    lab = math.lgamma(a + b)
    return la + lb - lab


def prob_worse(a: EvoArmStats, b: EvoArmStats) -> float:
    alpha_a = float(1 + a.clean)
    beta_a = float(1 + a.runs - a.clean)
    alpha_b = 1 + b.clean
    beta_b = float(1 + b.runs - b.clean)
    total = 0.0
    for i in range(alpha_b):
        fi = float(i)
        total += math.exp(
            lbeta(alpha_a + fi, beta_a + beta_b)
            - math.log(beta_b + fi)
            - lbeta(1 + fi, beta_b)
            - lbeta(alpha_a, beta_a)
        )
    return min(1.0, max(0.0, total))


def arm_line(lang: str, name: str, s: EvoArmStats) -> str:
    return locale.text(lang, "%s %d 次（一次成功 %s）", "%s: %d runs, %s first-pass success") % (
        name,
        s.runs,
        pct(s.rate),
    )


def judge_canary(c: EvoCanary) -> tuple[str, str]:
    return judge_canary_with_preferences(locale.CHINESE, c, None)


def judge_canary_with_preferences(
    lang: str, c: EvoCanary, preferences: list[str] | None
) -> tuple[str, str]:
    prob_worse_value = prob_worse(c.canary, c.control)
    stats = (
        arm_line(lang, locale.text(lang, "试用版", "Candidate"), c.canary)
        + locale.text(lang, "，", ", ")
        + arm_line(lang, locale.text(lang, "当前版", "Baseline"), c.control)
        + locale.text(lang, "，试用版更差的概率 %s", ", %s probability the candidate is worse.") % pct(prob_worse_value)
    )
    goal_metric = primary_efficiency_preference(preferences)
    has_goal, goal_before, goal_after, goal_delta_pct, goal_met = evaluate_canary_goal(
        c.control, c.canary, goal_metric
    )
    goal_label, goal_cmp = format_goal_comparison(lang, goal_metric, goal_before, goal_after, goal_delta_pct)

    if (
        c.canary.runs >= CanaryEarlyStopRuns
        and c.control.runs >= CanaryEarlyStopRuns
        and prob_worse_value >= CanaryEarlyStopProb
    ):
        return (
            EvoCanaryFailed,
            locale.text(
                lang,
                "试用版明显更差，已提前停止：",
                "Trial stopped early because the candidate was worse. ",
            )
            + stats,
        )
    if c.canary.runs < c.min_runs or c.control.runs < c.min_runs:
        msg = (
            locale.text(
                lang,
                "试用中，每组需要 %d 次运行：",
                "Trial in progress. Each group needs %d runs. ",
            )
            % c.min_runs
        ) + stats
        if has_goal:
            msg += locale.text(lang, "；当前 P1 %s：%s", " Current primary goal (%s): %s.") % (
                goal_label,
                goal_cmp,
            )
        return EvoCanaryRunning, msg
    if prob_worse_value >= CanaryFailProb:
        return (
            EvoCanaryFailed,
            locale.text(
                lang,
                "试用版效果更差，已停止试用：",
                "Trial stopped because the candidate performed worse. ",
            )
            + stats,
        )
    if has_goal and not goal_met:
        return (
            EvoCanaryFailed,
            locale.text(
                lang,
                "试用版未达成 P1 目标（%s），已停止试用：%s；%s",
                "Trial failed the primary goal (%s). %s. %s",
            )
            % (goal_label, goal_cmp, stats),
        )
    if has_goal and goal_met:
        return (
            EvoCanaryPassed,
            locale.text(
                lang,
                "试用版已达成 P1 目标（%s）且未退化：%s；%s",
                "Trial passed the primary goal (%s) without regressions. %s. %s",
            )
            % (goal_label, goal_cmp, stats),
        )
    return (
        EvoCanaryPassed,
        locale.text(
            lang,
            "试用版不差于当前版：",
            "The candidate performed at least as well as the baseline. ",
        )
        + stats,
    )


def canary_arm_metric_value(s: EvoArmStats, metric: str) -> tuple[float, bool]:
    if metric == EvoPrefTokens:
        if s.avg_tokens > 0:
            return float(s.avg_tokens), True
    elif metric == EvoPrefTools:
        if s.avg_tools > 0:
            return s.avg_tools, True
    elif metric == EvoPrefDuration and s.avg_duration > 0:
        return s.avg_duration, True
    return 0.0, False


def evaluate_canary_goal(
    control: EvoArmStats, candidate: EvoArmStats, metric: str
) -> tuple[bool, float, float, float, bool]:
    if metric == "":
        return False, 0.0, 0.0, 0.0, False
    cb, ok_b = canary_arm_metric_value(control, metric)
    ca, ok_a = canary_arm_metric_value(candidate, metric)
    if not ok_b or not ok_a or cb <= 0:
        return False, 0.0, 0.0, 0.0, False
    before = round1(cb)
    after = round1(ca)
    delta_pct = round1(((ca - cb) / cb) * 100.0)
    met = False
    if metric == EvoPrefTokens:
        met = delta_pct <= -CanaryGoalTokenMinDropPct
    elif metric == EvoPrefTools:
        met = delta_pct <= -CanaryGoalToolMinDropPct or (before - after) >= CanaryGoalToolMinAbsDrop
    elif metric == EvoPrefDuration:
        met = delta_pct <= -CanaryGoalDurationMinDropPct
    return True, before, after, delta_pct, met


def judge_watch(w: EvoWatch, age: dt.timedelta) -> tuple[str, str]:
    return judge_watch_with_healthy_runs(locale.CHINESE, w, age, 0)


def judge_watch_with_healthy_runs(
    lang: str, w: EvoWatch, age: dt.timedelta, healthy_runs: int
) -> tuple[str, str]:
    if age is None:
        age = dt.timedelta(0)
    prob_worse_value = prob_worse(w.current, w.baseline)
    stats = arm_line(lang, f"v{w.version}", w.current) + locale.text(lang, "，", ", ") + arm_line(
        lang,
        locale.text(lang, "发布前 v%d", "Previous version v%d") % w.prev_version,
        w.baseline,
    )
    if w.baseline.runs >= WatchMinBaseline:
        stats += locale.text(
            lang,
            "，新版本更差的概率 %s",
            ", %s probability the new version is worse.",
        ) % pct(prob_worse_value)
    min_check = w.min_runs
    if min_check <= 0:
        min_check = DefaultWatchMinRuns
    target_healthy = healthy_runs
    if target_healthy <= 0:
        target_healthy = min_check * watchHealthyFactor
    elif target_healthy < min_check:
        min_check = target_healthy
    if w.current.runs < min_check:
        if age >= WatchStaleAge:
            return (
                EvoWatchEnded,
                locale.text(
                    lang,
                    "观察期内运行太少，停止观察：",
                    "Monitoring ended because too few runs completed. ",
                )
                + stats,
            )
        return (
            EvoWatchWatching,
            locale.text(
                lang,
                "观察中，需要 %d 次运行：",
                "Monitoring in progress. At least %d runs are required. ",
            )
            % min_check
            + stats,
        )
    if w.baseline.runs < WatchMinBaseline:
        if w.current.runs >= target_healthy or age >= WatchMaxAge:
            return (
                EvoWatchEnded,
                locale.text(
                    lang,
                    "发布前的版本样本不足，只记录不判定：",
                    "Too few baseline samples for a verdict. ",
                )
                + stats,
            )
        return (
            EvoWatchWatching,
            locale.text(
                lang,
                "发布前的版本样本不足，只记录不判定：",
                "Too few baseline samples for a verdict. ",
            )
            + stats,
        )
    if prob_worse_value >= WatchDegradeProb:
        return (
            EvoWatchDegraded,
            locale.text(lang, "发布后效果变差：", "The released version is performing worse. ") + stats,
        )
    if w.current.runs >= target_healthy or age >= WatchMaxAge:
        return (
            EvoWatchHealthy,
            locale.text(
                lang,
                "发布后效果没有变差，结束观察：",
                "Monitoring complete. The released version held steady. ",
            )
            + stats,
        )
    return (
        EvoWatchWatching,
        locale.text(
            lang,
            "观察中，暂未发现变差：",
            "Monitoring in progress. No degradation has been observed. ",
        )
        + stats,
    )


CanaryBucket = canary_bucket
ClampCanary = clamp_canary
AssetRunScore = asset_run_score
AddScore = add_score
ProbWorse = prob_worse
JudgeCanary = judge_canary
JudgeCanaryWithPreferences = judge_canary_with_preferences
JudgeWatch = judge_watch
JudgeWatchWithHealthyRuns = judge_watch_with_healthy_runs