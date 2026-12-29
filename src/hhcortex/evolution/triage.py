"""Beta-Binomial triage and clusters."""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
import re
from functools import cmp_to_key

from hhcortex import locale
from hhcortex.domain.constants import (
    EvoVerdictFix,
    EvoVerdictNoise,
    EvoVerdictWatch,
)
from hhcortex.domain.evolution import content_hash, trim_evo_text
from hhcortex.domain.models import EvoClusterOccurrence, EvoSignal, EvoSignalCluster, EvoTriage

from ._common import (
    SignalRework,
    as_utc,
    pct,
    round2,
    round4,
    truncate_day,
)

TriagePriorStrength = 10.0
TriageHalfLife = dt.timedelta(days=7)
TriageFixProb = 0.9
TriageNoiseProb = 0.6
TriageMinWeeklyExcess = 1.0
TriageReworkWeight = 0.5
triageMaxDecideRuns = 300
triageDefaultWindow = 14
triageMaxTrendDays = 30


def problem_weight(kind: str) -> float:
    if kind == SignalRework:
        return TriageReworkWeight
    return 1.0


def decay_weight(now: dt.datetime | None, at: dt.datetime | None) -> float:
    now = as_utc(now)
    at = as_utc(at)
    if at is None or now is None or not at < now:
        return 1.0
    elapsed = (now - at).total_seconds()
    return math.pow(0.5, elapsed / TriageHalfLife.total_seconds())


def beta_cdf(x: float, a: float, b: float) -> float:
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    front = math.exp(a * math.log(x) + b * math.log1p(-x) - lbeta(a, b))
    if x < (a + 1) / (a + b + 2):
        return front * beta_cf(x, a, b) / a
    return 1 - front * beta_cf(1 - x, b, a) / b


def beta_cf(x: float, a: float, b: float) -> float:
    max_iter = 300
    eps = 1e-12
    tiny = 1e-300
    qab, qap, qam = a + b, a + 1, a - 1
    c, d = 1.0, 1 - qab * x / qap
    if abs(d) < tiny:
        d = tiny
    d = 1 / d
    h = d
    for m in range(1, max_iter + 1):
        fm = float(m)
        m2 = 2 * fm
        aa = fm * (b - fm) * x / ((qam + m2) * (a + m2))
        d = 1 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1 / d
        h *= d * c
        aa = -(a + fm) * (qab + fm) * x / ((a + m2) * (qap + m2))
        d = 1 + aa * d
        if abs(d) < tiny:
            d = tiny
        c = 1 + aa / c
        if abs(c) < tiny:
            c = tiny
        d = 1 / d
        delta = d * c
        h *= delta
        if abs(delta - 1) < eps:
            break
    return h


def lbeta(a: float, b: float) -> float:
    return math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)


def beta_quantile(p: float, a: float, b: float) -> float:
    lo, hi = 0.0, 1.0
    for _ in range(60):
        mid = (lo + hi) / 2
        if beta_cdf(mid, a, b) < p:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


@dataclasses.dataclass
class triageStats:
    n: float = 0.0
    k: float = 0.0
    runs: int = 0
    problem: float = 0.0
    stale: int = 0
    kinds: dict[str, int] = dataclasses.field(default_factory=dict)
    window_days: int = 0


def triage_baseline(n: float, k: float) -> float:
    if n < 1:
        return 0.1
    return min(0.9, max(0.02, k / n))


def eval_triage(lang: str, s: triageStats, p0: float) -> EvoTriage:
    m = TriagePriorStrength
    a = m * p0 + s.k
    b = m * (1 - p0) + max(0.0, s.n - s.k)
    t = EvoTriage(
        runs=s.runs,
        stale_runs=s.stale,
        problem_runs=round2(s.problem),
        kinds=dict(s.kinds or {}),
        baseline_rate=round4(p0),
        rate=round4(a / (a + b)),
        rate_low=round4(beta_quantile(0.05, a, b)),
        rate_high=round4(beta_quantile(0.95, a, b)),
        prob_worse=round4(1 - beta_cdf(p0, a, b)),
    )
    days = s.window_days
    if days <= 0:
        days = triageDefaultWindow
    t.weekly_runs = round2(float(s.runs) / float(days) * 7)
    t.weekly_excess = round2(max(0.0, t.rate - p0) * t.weekly_runs)
    t.score = round4(t.prob_worse * t.weekly_excess)
    if t.prob_worse >= TriageFixProb and t.weekly_excess >= TriageMinWeeklyExcess:
        t.verdict = EvoVerdictFix
        t.reason = locale.text(
            lang,
            "比项目平均差的概率 %s，每周约多 %.1f 次问题运行",
            "%s probability of being worse than the project average, with approximately %.1f "
            "additional problem runs per week.",
        ) % (pct(t.prob_worse), t.weekly_excess)
    elif t.prob_worse >= TriageFixProb:
        t.verdict = EvoVerdictWatch
        t.reason = locale.text(
            lang,
            "大概率比平均差，但每周只多 %.1f 次问题运行，影响小",
            "Likely worse than average, with a small impact of %.1f additional problem runs per week.",
        ) % t.weekly_excess
    elif t.prob_worse >= TriageNoiseProb:
        t.verdict = EvoVerdictWatch
        t.runs_to_decide = runs_to_decide(a, b, p0)
        if t.runs_to_decide > 0:
            t.reason = locale.text(
                lang,
                "证据还不够，按当前问题率再跑约 %d 次可判定",
                "More evidence is needed. At the current problem rate, run about %d more samples.",
            ) % t.runs_to_decide
        else:
            t.reason = locale.text(
                lang,
                "略高于项目平均，证据还不够",
                "Slightly above the project average. More evidence is needed.",
            )
    else:
        t.verdict = EvoVerdictNoise
        t.reason = locale.text(
            lang,
            "问题率与项目平均接近，可能是偶发",
            "The problem rate is close to the project average.",
        )
    return t


def runs_to_decide(a: float, b: float, p0: float) -> int:
    mean = a / (a + b)
    if mean <= p0:
        return 0

    def reach(r: int) -> bool:
        fr = float(r)
        return 1 - beta_cdf(p0, a + fr * mean, b + fr * (1 - mean)) >= TriageFixProb

    if not reach(triageMaxDecideRuns):
        return 0
    lo, hi = 0, triageMaxDecideRuns
    while hi - lo > 1:
        mid = (lo + hi) // 2
        if reach(mid):
            hi = mid
        else:
            lo = mid
    return hi


def verdict_severity(verdict: str) -> str:
    if verdict == EvoVerdictFix:
        return "high"
    if verdict == EvoVerdictWatch:
        return "medium"
    return "low"


def verdict_rank(verdict: str) -> int:
    if verdict == EvoVerdictFix:
        return 3
    if verdict == EvoVerdictWatch:
        return 2
    return 1


_cluster_digits = re.compile(r"[0-9]+")
_cluster_space = re.compile(r"\s+")


def cluster_label(detail: str) -> str:
    line = (detail or "").strip().split("\n", 1)[0].strip()
    if line == "":
        return "（无详情）"
    line = _cluster_digits.sub("#", line)
    line = _cluster_space.sub(" ", line)
    return trim_evo_text(line, 80)


class _ClusterAcc:
    __slots__ = ("cluster", "runs")

    def __init__(self, cluster: EvoSignalCluster) -> None:
        self.cluster = cluster
        self.runs: dict[str, EvoClusterOccurrence] = {}


def build_clusters(signals: list[EvoSignal], now: dt.datetime, days: int) -> list[EvoSignalCluster]:
    now = as_utc(now) or now
    by_key: dict[str, _ClusterAcc] = {}
    for sig in signals:
        if sig.run_id == "":
            continue
        label = cluster_label(sig.detail)
        key = (sig.kind or "") + "|" + (sig.node_id or "") + "|" + label.lower()
        x = by_key.get(key)
        if x is None:
            x = _ClusterAcc(
                EvoSignalCluster(
                    id=content_hash(key),
                    kind=sig.kind,
                    node_id=sig.node_id,
                    label=label,
                )
            )
            by_key[key] = x
        at = as_utc(sig.created_at)
        if at is None:
            at = now
        c = x.cluster
        c.count += 1
        if c.first_seen_at is None or at < c.first_seen_at:
            c.first_seen_at = at
        o = x.runs.get(sig.run_id)
        if o is None:
            o = EvoClusterOccurrence()
        o.count += 1
        if (
            o.run_id == ""
            or at > o.created_at
            or (at == o.created_at and (sig.detail or "") < (o.detail or ""))
        ):
            o.run_id = sig.run_id
            o.detail = sig.detail
            o.created_at = at
        x.runs[sig.run_id] = o
    out: list[EvoSignalCluster] = []
    for x in by_key.values():
        c = x.cluster
        weights: dict[str, float] = {}
        times: dict[str, dt.datetime] = {}
        occurrences = list(x.runs.values())
        for o in occurrences:
            weights[o.run_id] = 1.0
            times[o.run_id] = o.created_at

        def cmp_occ(a: EvoClusterOccurrence, b: EvoClusterOccurrence) -> int:
            if a.created_at != b.created_at:
                return -1 if a.created_at > b.created_at else 1
            if a.run_id < b.run_id:
                return -1
            if a.run_id > b.run_id:
                return 1
            return 0

        occurrences.sort(key=cmp_to_key(cmp_occ))
        c.occurrences = occurrences
        c.runs = len(occurrences)
        c.run_id = occurrences[0].run_id
        c.last_seen_at = occurrences[0].created_at
        c.trend = build_trend(now, days, weights, times)
        out.append(c)
    out.sort(key=lambda c: (-c.runs, -c.count, c.id))
    return out


def build_trend(
    now: dt.datetime,
    days: int,
    problems: dict[str, float],
    at: dict[str, dt.datetime | None],
) -> list[float]:
    if days <= 0:
        days = triageDefaultWindow
    days = min(days, triageMaxTrendDays)
    out = [0.0] * days
    now = as_utc(now) or now
    today = truncate_day(now)
    for item_id, weight in problems.items():
        t = as_utc(at.get(item_id))
        if t is None:
            t = now
        ago = int((today - truncate_day(t)).total_seconds() / 86400)
        ago = max(ago, 0)
        if ago < days:
            out[days - 1 - ago] += weight
    return out


TriageBaseline = triage_baseline
evalTriage = eval_triage
runsToDecide = runs_to_decide
verdictSeverity = verdict_severity
verdictRank = verdict_rank
clusterLabel = cluster_label
buildClusters = build_clusters
buildTrend = build_trend
decayWeight = decay_weight
problemWeight = problem_weight
betaCDF = beta_cdf
betaCF = beta_cf
betaQuantile = beta_quantile