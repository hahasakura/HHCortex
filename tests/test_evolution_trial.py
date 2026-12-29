from __future__ import annotations

import math

from hhcortex.domain.constants import (
    EvoCanaryFailed,
    EvoCanaryPassed,
    EvoCanaryRunning,
    EvoWatchDegraded,
    EvoWatchEnded,
    EvoWatchHealthy,
    EvoWatchWatching,
)
from hhcortex.domain.models import EvoArmStats, EvoCanary, EvoWatch, NodeRun, Run
from hhcortex.evolution import (
    add_score,
    asset_run_score,
    canary_bucket,
    clamp_canary,
    judge_canary,
    judge_watch,
    prob_worse,
    trial,
)


def arm(clean: int, reworked: int, failed: int) -> EvoArmStats:
    s = EvoArmStats()
    for _ in range(clean):
        add_score(s, 2)
    for _ in range(reworked):
        add_score(s, 1)
    for _ in range(failed):
        add_score(s, 0)
    return s


def test_prob_worse() -> None:
    assert abs(prob_worse(arm(0, 0, 0), arm(0, 0, 0)) - 0.5) <= 1e-9
    assert abs(prob_worse(arm(5, 0, 0), arm(5, 0, 0)) - 0.5) <= 1e-9
    assert abs(prob_worse(arm(0, 0, 1), arm(1, 0, 0)) - 5.0 / 6) <= 1e-9
    worse = prob_worse(arm(2, 1, 2), arm(5, 0, 0))
    better = prob_worse(arm(5, 0, 0), arm(2, 1, 2))
    assert worse >= 0.9 and abs(worse + better - 1) <= 1e-9


def test_asset_run_score() -> None:
    nodes = {"code": True}
    cases = [
        ("succeeded", NodeRun(status="succeeded"), 2, True),
        ("succeeded", NodeRun(status="succeeded", rework_count=1), 1, True),
        ("failed", NodeRun(status="failed"), 0, True),
        ("failed", NodeRun(status="succeeded"), 2, True),
        ("failed", NodeRun(status="pending"), 0, False),
        ("cancelled", NodeRun(status="failed"), 0, False),
        ("running", NodeRun(status="succeeded"), 0, False),
    ]
    for i, (status, node, score, ok) in enumerate(cases):
        got_score, got_ok = asset_run_score(
            Run(status=status, nodes={"code": node}),
            nodes,
        )
        assert (got_score, got_ok) == (score, ok), i


def test_canary_bucket_and_clamp() -> None:
    assert canary_bucket("run-1", "evp-1") == canary_bucket("run-1", "evp-1")
    in_bucket = 0
    for i in range(2000):
        if canary_bucket(f"run-{i}", "evp-x") < 30:
            in_bucket += 1
    assert 450 <= in_bucket <= 750
    assert clamp_canary(0, 0) == (trial.DefaultCanaryPercent, trial.DefaultCanaryMinRuns)
    assert clamp_canary(100, 1) == (trial.MaxCanaryPercent, trial.CanaryEarlyStopRuns)


def test_judge_canary() -> None:
    c = EvoCanary(min_runs=5, canary=arm(2, 0, 0), control=arm(3, 0, 0))
    status, _ = judge_canary(c)
    assert status == EvoCanaryRunning
    c.canary, c.control = arm(0, 0, 3), arm(3, 0, 0)
    status, verdict = judge_canary(c)
    assert status == EvoCanaryFailed and "提前停止" in verdict
    c.canary, c.control = arm(5, 1, 0), arm(5, 0, 1)
    status, verdict = judge_canary(c)
    assert status == EvoCanaryPassed and "不差于当前版" in verdict
    c.canary, c.control = arm(3, 2, 1), arm(6, 0, 0)
    status, _ = judge_canary(c)
    assert status == EvoCanaryFailed


def test_judge_watch() -> None:
    import datetime as dt

    w = EvoWatch(
        version=3,
        prev_version=2,
        min_runs=5,
        baseline=arm(9, 1, 0),
        current=arm(2, 0, 0),
    )
    status, _ = judge_watch(w, dt.timedelta(hours=1))
    assert status == EvoWatchWatching
    status, _ = judge_watch(w, trial.WatchStaleAge)
    assert status == EvoWatchEnded
    w.current = arm(2, 0, 3)
    status, verdict = judge_watch(w, dt.timedelta(hours=1))
    assert status == EvoWatchDegraded and "变差" in verdict
    w.current = arm(9, 1, 0)
    status, _ = judge_watch(w, dt.timedelta(hours=1))
    assert status == EvoWatchHealthy
    w.baseline, w.current = arm(1, 0, 0), arm(0, 0, 5)
    status, verdict = judge_watch(w, dt.timedelta(hours=1))
    assert status == EvoWatchWatching and "样本不足" in verdict


_ = math