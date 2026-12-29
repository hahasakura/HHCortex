"""SOP metrics helpers."""

from __future__ import annotations

import dataclasses
import datetime as dt
import math
from collections.abc import Callable
from typing import Any

from hhcortex import locale
from hhcortex.domain._util import go_quote
from hhcortex.domain.constants import (
    EvoAssetAgent,
    EvoAssetRule,
    EvoFindingOpen,
    EvoPrefClean,
    EvoPrefDuration,
    EvoPrefTokens,
    EvoPrefTools,
    EvoProposalCanary,
    EvoProposalDrafting,
    EvoProposalPending,
    EvoProposalValidating,
    EvoSOPStageGray,
    EvoSOPStageMonitor,
    EvoSOPStageOptimize,
    EvoVersionBaseline,
    EvoVersionChatbot,
    EvoVersionEvolution,
    EvoVersionManual,
    EvoVersionRollback,
    RunEvalSucceeded,
)
from hhcortex.domain.evolution import trim_evo_text
from hhcortex.domain.models import (
    AssetVersion,
    EvoFinding,
    EvoProposal,
    EvoSignal,
    EvoSOPAssetRef,
    EvoSOPChangeFile,
    EvoSOPExternalEdit,
    EvoSOPMetrics,
    EvoSOPPolicy,
    EvoSOPProblemItem,
    EvoSOPVersionPoint,
    Run,
    RunEvalRecord,
    TokenUsage,
    WorkflowDefinition,
)

from ._common import (
    SignalEvalLow,
    SignalNodeFailed,
    SignalRework,
    SignalSOPDetection,
    SignalSOPPreference,
    SignalUserFeedback,
    as_utc,
    first_text,
    go_round,
    round1,
    round4,
    utc_now,
)
from .replay import run_score as RunScore

SOPNoGainSleepThreshold = 3
SOPSleepBackoffDays = [1, 3, 7, 14]

sopPreferenceOrder = [EvoPrefTokens, EvoPrefTools, EvoPrefDuration, EvoPrefClean]


def next_sop_sleep_duration(stage: int) -> dt.timedelta:
    stage = max(stage, 1)
    idx = stage - 1
    if idx >= len(SOPSleepBackoffDays):
        idx = len(SOPSleepBackoffDays) - 1
    return dt.timedelta(days=SOPSleepBackoffDays[idx])


def is_sop_policy_sleeping(policy: EvoSOPPolicy, now: dt.datetime | None) -> bool:
    now = as_utc(now)
    if now is None:
        now = utc_now()
    until = as_utc(policy.sleeping_until)
    return until is not None and now < until


def apply_sop_proposal_outcome(
    policy: EvoSOPPolicy, gained: bool, reason: str, now: dt.datetime | None
) -> EvoSOPPolicy:
    now = as_utc(now)
    if now is None:
        now = utc_now()
    policy = dataclasses.replace(policy)
    if gained:
        policy.consecutive_no_gain = 0
        policy.sleep_stage = 0
        policy.sleeping_until = None
        policy.sleep_reason = ""
        return policy
    policy.consecutive_no_gain += 1
    if policy.consecutive_no_gain >= SOPNoGainSleepThreshold:
        policy.sleep_stage += 1
        dur = next_sop_sleep_duration(policy.sleep_stage)
        days = int(dur.total_seconds() // (24 * 3600))
        policy.sleeping_until = now + dur
        base = (
            f"连续 {policy.consecutive_no_gain} 次优化未产生有效收益，"
            f"已自动休眠 {days} 天（可随时手动重新开启）"
        )
        r = (reason or "").strip()
        if r != "":
            base += "：" + trim_evo_text(r, 80)
        policy.sleep_reason = base
    return policy


def wake_sop_policy(policy: EvoSOPPolicy) -> EvoSOPPolicy:
    policy = dataclasses.replace(policy)
    policy.enabled = True
    policy.consecutive_no_gain = 0
    policy.sleep_stage = 0
    policy.sleeping_until = None
    policy.sleep_reason = ""
    return policy


def sop_preference_labels(lang: str, prefs: list[str] | None) -> list[str]:
    labels = {
        EvoPrefTokens: locale.text(lang, "减少 Token 消耗", "Reduce token usage"),
        EvoPrefTools: locale.text(lang, "减少工具调用次数", "Reduce tool calls"),
        EvoPrefDuration: locale.text(lang, "缩短执行耗时", "Reduce run duration"),
        EvoPrefClean: locale.text(lang, "提高一次成功率", "Improve first-pass success"),
    }
    out: list[str] = []
    for k in normalize_sop_preferences(prefs or []):
        if k in labels:
            out.append(labels[k])
    return out


def sop_preference_priority_text(lang: str, prefs: list[str] | None) -> str:
    labels = sop_preference_labels(lang, prefs)
    return " > ".join(f"P{i + 1} {label}" for i, label in enumerate(labels))


def sop_preference_prompt_guidance(lang: str, prefs: list[str] | None) -> str:
    labels = sop_preference_labels(lang, prefs)
    if len(labels) == 0:
        return ""
    if len(labels) == 1:
        return locale.text(
            lang,
            "首要目标（P1）：%s。本轮改动必须重点围绕该维度给出实质、可验证的改进，同时不得破坏产物正确性与验收门禁。",
            "Primary goal (P1): %s. Make a measurable improvement while preserving output correctness and verification gates.",
        ) % labels[0]
    chain = sop_preference_priority_text(lang, prefs)
    secondary = [f"P{i + 1} {labels[i]}" for i in range(1, len(labels))]
    return locale.text(
        lang,
        "优化优先级（冲突时严格按顺位保障）：%s。首要目标（P1 %s）必须优先获得实质性收益；次要目标（%s）仅在不损害更高优先级收益的前提下顺带优化；若目标存在权衡冲突，优先保障靠前顺位，且始终不得破坏产物正确性与验收门禁。",
        "Optimization priorities: %s. Make a measurable improvement to P1 (%s). Improve lower priorities (%s) "
        "only where doing so preserves higher-priority gains. Preserve output correctness and verification gates.",
    ) % (chain, labels[0], locale.text(lang, "、", ", ").join(secondary))


def compare_runs_by_preference(a: Run, b: Run, pref: str) -> int:
    if pref == EvoPrefTokens:
        ta, tb = run_tokens(a), run_tokens(b)
        if ta != tb:
            return -1 if ta > tb else 1
    elif pref == EvoPrefTools:
        ca, cb = run_tool_calls(a), run_tool_calls(b)
        if ca != cb:
            return -1 if ca > cb else 1
    elif pref == EvoPrefDuration:
        da, db = run_duration_ms(a), run_duration_ms(b)
        if da != db:
            return -1 if da > db else 1
    elif pref == EvoPrefClean:
        sa, sb = RunScore(a), RunScore(b)
        if sa != sb:
            return -1 if sa < sb else 1
        ha, hb = compute_run_heuristic_score(a), compute_run_heuristic_score(b)
        if ha != hb:
            return -1 if ha < hb else 1
    return 0


def build_sop_preference_finding(
    lang: str,
    project_id: str,
    wf: WorkflowDefinition,
    asset_kind: str,
    asset_id: str,
    asset_name: str,
    node_id: str,
    policy: EvoSOPPolicy,
    batch_runs: list[Run],
    metrics: EvoSOPMetrics,
) -> EvoFinding:
    from functools import cmp_to_key

    prefs = normalize_sop_preferences(policy.preferences)
    priority_text = sop_preference_priority_text(lang, prefs)
    guidance = sop_preference_prompt_guidance(lang, prefs)
    scored = list(batch_runs)

    def cmp_runs(x: Run, y: Run) -> int:
        for pref in prefs:
            c = compare_runs_by_preference(x, y, pref)
            if c != 0:
                return c
        tx, ty = run_tokens(x), run_tokens(y)
        if tx != ty:
            return -1 if tx > ty else 1
        return 0

    scored.sort(key=cmp_to_key(cmp_runs))
    signals: list[EvoSignal] = []
    sample_ids: list[str] = []
    for r in scored:
        if len(sample_ids) >= 6:
            break
        sample_ids.append(r.id)
        detail = locale.text(
            lang,
            "优化优先级：%s。本运行消耗 %d Token、%d 次工具调用、耗时 %.1fs（状态 %s）。%s",
            "Optimization priorities: %s. Run metrics: %d tokens, %d tool calls, %.1fs, status %s. %s",
        ) % (
            priority_text,
            run_tokens(r),
            run_tool_calls(r),
            float(run_duration_ms(r)) / 1000.0,
            r.status,
            guidance,
        )
        signals.append(
            EvoSignal(
                project_id=project_id,
                run_id=r.id,
                node_id=node_id,
                kind=SignalSOPPreference,
                detail=detail,
                created_at=r.created_at,
            )
        )
    name_value = first_text(wf.name, wf.id)
    name_arg = go_quote(name_value) if lang == locale.ENGLISH else name_value
    summary = locale.text(
        lang,
        "LOOP「%s」近 %d 次运行统计：平均 Token %d、平均工具调用 %.1f 次、平均耗时 %.1fs、一次成功率 %.0f%%。%s",
        "LOOP %s, last %d runs: average tokens %d, tool calls %.1f, duration %.1fs, first-pass success %.0f%%. %s",
    ) % (
        name_arg,
        metrics.runs,
        metrics.avg_tokens,
        metrics.avg_tools,
        metrics.avg_duration,
        metrics.clean_rate * 100,
        guidance,
    )
    now = utc_now()
    return EvoFinding(
        project_id=project_id,
        asset_kind=asset_kind,
        asset_id=asset_id,
        asset_name=first_text(asset_name, asset_id),
        title=locale.text(lang, "按优先级优化（%s）", "Optimize by priority (%s)") % priority_text,
        summary=summary,
        signals=signals,
        sample_run_ids=sample_ids,
        workflow_ids=[wf.id],
        status=EvoFindingOpen,
        first_seen_at=now,
        last_seen_at=now,
    )


def _usage_total(u: TokenUsage | None) -> int:
    if u is None:
        return 0
    if u.total_tokens > 0:
        return u.total_tokens
    return (
        (u.input_tokens or 0)
        + (u.output_tokens or 0)
        + (u.cache_read_tokens or 0)
        + (u.cache_write_tokens or 0)
        + (u.reasoning_tokens or 0)
    )


def run_tokens(run: Run) -> int:
    t = _usage_total(run.usage)
    if t > 0:
        return t
    total = 0
    for nr in (run.nodes or {}).values():
        if nr is not None:
            total += node_tokens(nr)
    return total


def node_tokens(nr: Any) -> int:
    return _usage_total(getattr(nr, "usage", None))


def run_tool_calls(run: Run) -> int:
    if (run.tool_calls or 0) > 0:
        return run.tool_calls
    total = 0
    for nr in (run.nodes or {}).values():
        if nr is not None:
            total += nr.tool_calls or 0
    return total


def run_duration_ms(run: Run) -> int:
    timing = run.timing
    if timing is not None:
        if (timing.execution_ms or 0) > 0:
            return timing.execution_ms
        if (timing.wall_ms or 0) > 0:
            return timing.wall_ms
    created = as_utc(run.created_at)
    updated = as_utc(run.updated_at)
    if created is not None and updated is not None and updated > created:
        return int((updated - created).total_seconds() * 1000)
    return 0


def normalize_sop_preferences(prefs: list[str] | None) -> list[str]:
    allowed = {k: True for k in sopPreferenceOrder}
    seen: dict[str, bool] = {}
    out: list[str] = []
    for raw in prefs or []:
        k = (raw or "").strip().lower()
        if not allowed.get(k) or seen.get(k):
            continue
        seen[k] = True
        out.append(k)
    if len(out) == 0:
        return [EvoPrefTokens]
    return out


def normalize_sop_batch_size(n: int) -> int:
    if n <= 0:
        return 10
    if n > 100:
        return 100
    return n


def format_sop_version(v: int) -> str:
    if v <= 0:
        v = 1
    return f"v{v}"


def compute_run_heuristic_score(run: Run) -> int:
    return int(go_round(compute_run_heuristic_score_float(run)))


def compute_run_heuristic_score_float(run: Run) -> float:
    rs = RunScore(run)
    repeats = 0
    for nr in (run.nodes or {}).values():
        if nr is not None:
            repeats += (nr.rework_count or 0) + max(0, (nr.attempt or 0) - 1)
    step_pts = float(max(0, 15 - repeats * 5))

    tool_fails = 0
    for ev in run.telemetry or []:
        if ev.category == "tool" and (ev.error is not None or ev.phase == "error" or ev.level == "error"):
            tool_fails += 1
    tool_rel_pts = float(max(0, 10 - tool_fails * 3))

    eff_pts = 0.0
    if rs > 0:
        tokens = run_tokens(run)
        if tokens <= 0:
            eff_pts += 7.5
        else:
            eff_pts += smooth_decay_score(15.0, float(tokens), 120_000.0)
        tools = run_tool_calls(run)
        if tools <= 0:
            eff_pts += 5.0
        else:
            eff_pts += smooth_decay_score(10.0, float(tools), 10.0)
        dur_ms = run_duration_ms(run)
        if dur_ms <= 0:
            eff_pts += 5.0
        else:
            eff_pts += smooth_decay_score(10.0, float(dur_ms) / 1000.0, 60.0)

    if rs == 2:
        score = 40.0 + step_pts + tool_rel_pts + eff_pts
    elif rs == 1:
        score = 28.0 + step_pts + tool_rel_pts + 0.6 * eff_pts
    else:
        score = 8.0 + 0.4 * (step_pts + tool_rel_pts)
    if score < 0:
        return 0.0
    if score > 100:
        return 100.0
    return score


def smooth_decay_score(max_pts: float, value: float, half_point: float) -> float:
    if value <= 0 or half_point <= 0:
        return max_pts
    return max_pts / (1.0 + math.pow(value / half_point, 1.2))


def summarize_sop_runs(runs: list[Run], evals: dict[str, RunEvalRecord] | None) -> EvoSOPMetrics:
    m = EvoSOPMetrics()
    total_dur_ms = 0
    dur_runs = 0
    eval_sum = 0
    eval_count = 0
    heur_sum = 0.0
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
        if evals is not None:
            rec = evals.get(run.id)
            if rec is not None and rec.status == RunEvalSucceeded and not rec.sop_detection:
                eval_sum += rec.score
                eval_count += 1
        heur_sum += compute_run_heuristic_score_float(run)
    if m.runs == 0:
        return m
    m.avg_tokens = m.total_tokens // m.runs
    m.avg_tools = round1(float(m.total_tools) / float(m.runs))
    if dur_runs > 0:
        m.avg_duration = round1(float(total_dur_ms) / float(dur_runs) / 1000.0)
    m.clean_rate = round4(float(m.clean_count) / float(m.runs))
    if eval_count > 0:
        m.score = int(go_round(float(eval_sum) / float(eval_count)))
        m.scored_runs = eval_count
        m.score_source = "eval"
    else:
        m.score = int(go_round(heur_sum / float(m.runs)))
        m.scored_runs = m.runs
        m.score_source = "heuristic"
    return m


def build_sop_versions(
    wf: WorkflowDefinition, runs: list[Run], evals: dict[str, RunEvalRecord] | None, batch_size: int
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
                metrics=summarize_sop_runs(group, evals),
            )
        )
    return points


def determine_sop_stage(
    proposals: list[EvoProposal] | None,
) -> tuple[str, EvoProposal | None, EvoProposal | None]:
    if not proposals:
        return EvoSOPStageMonitor, None, None
    ordered = list(proposals)
    ordered.sort(
        key=lambda p: (as_utc(p.updated_at) or dt.datetime.min, as_utc(p.created_at) or dt.datetime.min),
        reverse=True,
    )
    for p in ordered:
        if p.status == EvoProposalCanary:
            return EvoSOPStageGray, p, p
    for p in ordered:
        if p.status in (EvoProposalDrafting, EvoProposalValidating, EvoProposalPending):
            return EvoSOPStageOptimize, p, p
    return EvoSOPStageMonitor, None, ordered[0]


def build_asset_diff_file(
    kind: str, asset_id: str, name: str, old_text: str, new_text: str
) -> EvoSOPChangeFile | None:
    if (old_text or "").strip() == "" and (new_text or "").strip() == "":
        return None
    prefix = "assets/"
    if kind == EvoAssetAgent:
        prefix = "roles/"
    elif kind == EvoAssetRule:
        prefix = "rules/"
    file_key = (asset_id or "").strip()
    if file_key == "":
        file_key = (name or "").strip()
    lines = compact_unified_diff(old_text, new_text, 2, 120)
    if not lines:
        return None
    return EvoSOPChangeFile(
        path=prefix + file_key + ".md",
        asset_kind=kind,
        asset_id=asset_id,
        asset_name=name,
        lines=lines,
    )


def build_sop_change_files(p: EvoProposal | None) -> list[EvoSOPChangeFile]:
    if p is None:
        return []
    file = build_asset_diff_file(p.asset_kind, p.asset_id, p.asset_name, p.base_content, p.candidate_content)
    if file is None:
        return []
    return [file]


def split_sop_versions_by_asset_history(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    evals: dict[str, RunEvalRecord] | None,
    asset: EvoSOPAssetRef,
    versions: list[AssetVersion],
    run_pin_version: dict[str, int] | None,
    batch_size: int,
) -> list[EvoSOPVersionPoint]:
    return _split_sop_versions_by_asset_history_with(
        wf,
        points,
        runs,
        asset,
        versions,
        run_pin_version,
        batch_size,
        lambda group: summarize_sop_runs(group, evals),
    )


def split_sop_versions_by_asset_history_with_scorer(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    baseline: Any,
    assertions: list[Any],
    asset: EvoSOPAssetRef,
    versions: list[AssetVersion],
    run_pin_version: dict[str, int] | None,
    batch_size: int,
) -> list[EvoSOPVersionPoint]:
    from .scorer import summarize_sop_runs_with_scorer

    return _split_sop_versions_by_asset_history_with(
        wf,
        points,
        runs,
        asset,
        versions,
        run_pin_version,
        batch_size,
        lambda group: summarize_sop_runs_with_scorer(group, baseline, assertions),
    )


def _split_sop_versions_by_asset_history_with(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    asset: EvoSOPAssetRef,
    versions: list[AssetVersion],
    run_pin_version: dict[str, int] | None,
    batch_size: int,
    summarize: Callable[[list[Run]], EvoSOPMetrics],
) -> list[EvoSOPVersionPoint]:
    if not points or len(versions) < 2 or (asset.id or "").strip() == "":
        return points
    batch_size = normalize_sop_batch_size(batch_size)
    current_ver = wf.version
    if current_ver <= 0:
        current_ver = 1
    cur_idx = -1
    for i, pt in enumerate(points):
        if pt.current:
            cur_idx = i
            break
    if cur_idx < 0:
        return points

    asc = sorted(versions, key=lambda v: v.version)
    ver_by_num = {v.version: v for v in asc}
    latest_ver = asc[-1]
    live_ver_num = asset.current_version
    if live_ver_num <= 0:
        live_ver_num = latest_ver.version
    live_hash = ver_by_num[live_ver_num].hash if live_ver_num in ver_by_num else ""

    def resolve_run_ver(r: Run) -> int:
        if run_pin_version is not None:
            v = run_pin_version.get(r.id)
            if v is not None and v > 0 and v in ver_by_num:
                return v
        matched = asc[0].version
        created = as_utc(r.created_at)
        for v in asc:
            vc = as_utc(v.created_at)
            if vc is not None and created is not None and created >= vc:
                matched = v.version
        return matched

    runs_by_asset_ver: dict[int, list[Run]] = {}
    for r in runs:
        if RunScore(r) < 0:
            continue
        v = r.workflow_snapshot.version
        if v <= 0:
            v = 1
        if v != current_ver:
            continue
        av = resolve_run_ver(r)
        runs_by_asset_ver.setdefault(av, []).append(r)

    active_nums = [v.version for v in asc if runs_by_asset_ver.get(v.version) or v.version == live_ver_num]
    if len(active_nums) < 2:
        out = [dataclasses.replace(pt) for pt in points]
        v = ver_by_num.get(live_ver_num) or AssetVersion()
        if v.source != "" and v.source != EvoVersionBaseline:
            out[cur_idx].source = v.source
            out[cur_idx].change_note = asset_version_change_note(v, asset.name)
            out[cur_idx].asset_kind = asset.kind
            out[cur_idx].asset_id = asset.id
            out[cur_idx].asset_name = asset.name
        return out

    split_points: list[EvoSOPVersionPoint] = []
    for num in active_nums:
        v = ver_by_num.get(num) or AssetVersion()
        group = list(runs_by_asset_ver.get(num) or [])
        group.sort(key=lambda r: as_utc(r.created_at) or dt.datetime.min, reverse=True)
        if len(group) > batch_size:
            group = group[:batch_size]
        is_current = num == live_ver_num
        label = f"{format_sop_version(current_ver)} · {asset_version_short_tag(v.source)} v{num}"
        if v.source == EvoVersionBaseline or v.source == "":
            label = f"{format_sop_version(current_ver)} · 角色 v{num}"
        rollback_ver = 0
        if not is_current and not asset.read_only and (live_hash == "" or v.hash != live_hash):
            rollback_ver = num
        split_points.append(
            EvoSOPVersionPoint(
                version=label,
                current=is_current,
                source=v.source,
                change_note=asset_version_change_note(v, asset.name),
                asset_kind=asset.kind,
                asset_id=asset.id,
                asset_name=asset.name,
                rollback_version=rollback_ver,
                metrics=summarize(group),
            )
        )
    return points[:cur_idx] + split_points + points[cur_idx + 1 :]


def asset_version_short_tag(source: str) -> str:
    if source == EvoVersionChatbot:
        return "Chatbot"
    if source == EvoVersionManual:
        return "手动"
    if source == EvoVersionEvolution:
        return "进化"
    if source == EvoVersionRollback:
        return "回滚"
    return "角色"


def asset_version_change_note(v: AssetVersion, asset_name: str) -> str:
    name = first_text(asset_name, v.asset_id)
    if v.source == EvoVersionChatbot:
        return f"Chatbot 修改「{name}」"
    if v.source == EvoVersionManual:
        return f"手动修改「{name}」"
    if v.source == EvoVersionEvolution:
        return f"自动进化发布「{name}」"
    if v.source == EvoVersionRollback:
        if (v.note or "").strip() != "":
            return f"「{name}」{v.note.strip()}"
        return f"版本回滚「{name}」"
    return f"基线版本「{name}」"


def split_sop_versions_with_external_edits(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    evals: dict[str, RunEvalRecord] | None,
    edits: list[EvoSOPExternalEdit],
    batch_size: int,
) -> list[EvoSOPVersionPoint]:
    return _split_sop_versions_with_external_edits_with(
        wf,
        points,
        runs,
        edits,
        batch_size,
        lambda group: summarize_sop_runs(group, evals),
    )


def split_sop_versions_with_external_edits_with_scorer(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    baseline: Any,
    assertions: list[Any],
    edits: list[EvoSOPExternalEdit],
    batch_size: int,
) -> list[EvoSOPVersionPoint]:
    from .scorer import summarize_sop_runs_with_scorer

    return _split_sop_versions_with_external_edits_with(
        wf,
        points,
        runs,
        edits,
        batch_size,
        lambda group: summarize_sop_runs_with_scorer(group, baseline, assertions),
    )


def _split_sop_versions_with_external_edits_with(
    wf: WorkflowDefinition,
    points: list[EvoSOPVersionPoint],
    runs: list[Run],
    edits: list[EvoSOPExternalEdit],
    batch_size: int,
    summarize: Callable[[list[Run]], EvoSOPMetrics],
) -> list[EvoSOPVersionPoint]:
    if not points or not edits:
        return points
    batch_size = normalize_sop_batch_size(batch_size)
    latest_edit = edits[0]
    edit_at = as_utc(latest_edit.created_at)
    if edit_at is None:
        return points
    current_ver = wf.version
    if current_ver <= 0:
        current_ver = 1
    cur_idx = -1
    for i, pt in enumerate(points):
        if pt.current:
            cur_idx = i
            break
    if cur_idx < 0:
        return points

    cur_runs: list[Run] = []
    for r in runs:
        if RunScore(r) < 0:
            continue
        v = r.workflow_snapshot.version
        if v <= 0:
            v = 1
        if v == current_ver:
            cur_runs.append(r)

    before: list[Run] = []
    after: list[Run] = []
    for r in cur_runs:
        created = as_utc(r.created_at)
        if created is not None and created >= edit_at:
            after.append(r)
        else:
            before.append(r)
    source_label = "手动修改"
    tag = "手动"
    if latest_edit.source == EvoVersionChatbot:
        source_label = "Chatbot 修改"
        tag = "Chatbot"
    elif latest_edit.source == EvoVersionRollback:
        source_label = "版本回滚"
        tag = "回滚"
    note = f"{source_label}「{first_text(latest_edit.asset_name, latest_edit.asset_id)}」"
    prev_asset_ver = latest_edit.version - 1 if latest_edit.version > 1 else 0

    out = [dataclasses.replace(pt) for pt in points]
    if len(before) == 0:
        out[cur_idx].source = latest_edit.source
        out[cur_idx].change_note = note
        out[cur_idx].asset_kind = latest_edit.asset_kind
        out[cur_idx].asset_id = latest_edit.asset_id
        out[cur_idx].asset_name = latest_edit.asset_name
        return out

    before.sort(key=lambda r: as_utc(r.created_at) or dt.datetime.min, reverse=True)
    if len(before) > batch_size:
        before = before[:batch_size]
    after.sort(key=lambda r: as_utc(r.created_at) or dt.datetime.min, reverse=True)
    if len(after) > batch_size:
        after = after[:batch_size]

    out[cur_idx].current = False
    out[cur_idx].metrics = summarize(before)
    if prev_asset_ver > 0:
        out[cur_idx].asset_kind = latest_edit.asset_kind
        out[cur_idx].asset_id = latest_edit.asset_id
        out[cur_idx].asset_name = latest_edit.asset_name
        out[cur_idx].rollback_version = prev_asset_ver
    rev_point = EvoSOPVersionPoint(
        version=f"{format_sop_version(current_ver)} · {tag}",
        current=True,
        source=latest_edit.source,
        change_note=note,
        asset_kind=latest_edit.asset_kind,
        asset_id=latest_edit.asset_id,
        asset_name=latest_edit.asset_name,
        metrics=summarize(after),
    )
    return out[: cur_idx + 1] + [rev_point] + out[cur_idx + 1 :]


def compact_unified_diff(
    old_text: str, new_text: str, context_lines: int, max_lines: int
) -> list[tuple[str, str]]:
    a = split_non_empty_end(old_text)
    b = split_non_empty_end(new_text)
    raw: list[tuple[str, str]] = []
    if len(a) * len(b) > 250000:
        a_set = {line: True for line in a}
        b_set = {line: True for line in b}
        for line in a:
            if not b_set.get(line):
                raw.append(("del", line))
        for line in b:
            if not a_set.get(line):
                raw.append(("add", line))
    else:
        n, m = len(a), len(b)
        dp = [[0] * (m + 1) for _ in range(n + 1)]
        for i in range(n - 1, -1, -1):
            for j in range(m - 1, -1, -1):
                if a[i] == b[j]:
                    dp[i][j] = dp[i + 1][j + 1] + 1
                elif dp[i + 1][j] >= dp[i][j + 1]:
                    dp[i][j] = dp[i + 1][j]
                else:
                    dp[i][j] = dp[i][j + 1]
        i = j = 0
        while i < n and j < m:
            if a[i] == b[j]:
                raw.append(("ctx", a[i]))
                i += 1
                j += 1
            elif dp[i + 1][j] >= dp[i][j + 1]:
                raw.append(("del", a[i]))
                i += 1
            else:
                raw.append(("add", b[j]))
                j += 1
        while i < n:
            raw.append(("del", a[i]))
            i += 1
        while j < m:
            raw.append(("add", b[j]))
            j += 1

    has_change = False
    keep = [False] * len(raw)
    for idx, item in enumerate(raw):
        if item[0] != "ctx":
            has_change = True
            lo = max(0, idx - context_lines)
            hi = min(len(raw) - 1, idx + context_lines)
            for k in range(lo, hi + 1):
                keep[k] = True
    if not has_change:
        return []
    out: list[tuple[str, str]] = []
    for idx, item in enumerate(raw):
        if not keep[idx]:
            continue
        out.append(item)
        if len(out) >= max_lines:
            break
    return out


def split_non_empty_end(s: str) -> list[str]:
    if s == "":
        return []
    return s.replace("\r\n", "\n").split("\n")


def build_sop_problems(
    findings: list[EvoFinding],
    signals: list[EvoSignal],
    preferences: list[str] | None,
    active: EvoProposal | None,
) -> list[EvoSOPProblemItem]:
    norm_prefs = normalize_sop_preferences(preferences)
    primary_pref = norm_prefs[0]
    pref_rank = {p: i + 1 for i, p in enumerate(norm_prefs)}
    fix_hint = ""
    if active is not None and (active.title or "").strip() != "":
        fix_hint = active.title
        if (
            active.review is not None
            and active.review.changes
            and (active.review.changes[0].title or "").strip() != ""
        ):
            fix_hint = active.review.changes[0].title

    class acc:
        def __init__(self, item: EvoSOPProblemItem) -> None:
            self.item = item
            self.runs: dict[str, bool] = {}

    by_key: dict[str, acc] = {}

    def add_item(kind: str, title: str, detail: str, run_id: str, hits: int, runs: int) -> None:
        pref_key = sop_signal_pref_key(kind, primary_pref)
        k = kind + "|" + title
        a = by_key.get(k)
        if a is None:
            a = acc(
                EvoSOPProblemItem(
                    key=pref_key,
                    title=trim_evo_text(title, 120),
                    detail=trim_evo_text(detail, 240),
                    fix=fix_hint,
                )
            )
            by_key[k] = a
        a.item.hits += max(1, hits)
        a.item.runs = max(a.item.runs, runs)
        if run_id != "":
            a.runs[run_id] = True

    for f in findings:
        if f.clusters:
            for c in f.clusters:
                title = (c.label or "").strip()
                if title == "":
                    title = f.title
                detail = (
                    f"涉及资产「{first_text(f.asset_name, f.asset_id)}」，"
                    f"近批次出现 {c.count} 次（{c.runs} 次运行）"
                )
                add_item(c.kind, title, detail, "", c.count, c.runs)
            continue
        if f.signals:
            for s in f.signals:
                add_item(s.kind, first_text(s.detail, f.title), f.summary, s.run_id, 1, 1)

    if len(by_key) == 0:
        for s in signals:
            add_item(s.kind, sop_signal_label(s.kind), s.detail, s.run_id, 1, 1)

    items: list[EvoSOPProblemItem] = []
    for a in by_key.values():
        a.item.runs = max(a.item.runs, len(a.runs))
        items.append(a.item)
    items.sort(key=lambda item: (-pref_rank.get(item.key, 999999), -item.hits, item.title))
    if len(items) > 12:
        items = items[:12]
    return items


def sop_signal_pref_key(kind: str, primary_pref: str) -> str:
    if kind == SignalSOPPreference:
        if primary_pref != "":
            return primary_pref
        return EvoPrefTokens
    if kind == SignalSOPDetection:
        return EvoPrefTools
    if kind in (SignalNodeFailed, SignalRework, SignalEvalLow, SignalUserFeedback):
        return EvoPrefClean
    return EvoPrefTokens


def sop_signal_label(kind: str) -> str:
    if kind == SignalSOPDetection:
        return "LOOP 轨迹效率异常"
    if kind == SignalRework:
        return "节点打回返工"
    if kind == SignalNodeFailed:
        return "节点执行失败"
    if kind == SignalEvalLow:
        return "评测得分偏低"
    if kind == SignalUserFeedback:
        return "人工反馈问题"
    return "执行效率异常"


def last_run_summary_note(
    run: Run | None, signals: list[EvoSignal], sop_detection: RunEvalRecord | None
) -> str:
    if run is None:
        return "暂无运行记录"
    if (
        sop_detection is not None
        and sop_detection.status == RunEvalSucceeded
        and not sop_detection.passed
    ):
        summary = ""
        if sop_detection.result is not None:
            summary = (sop_detection.result.summary or "").strip()
        if summary != "":
            return "最近 1 次 · " + trim_evo_text(summary, 48)
        return "最近 1 次 · LOOP 检测发现效率问题"
    seen: dict[str, bool] = {}
    labels: list[str] = []
    for s in signals:
        if s.run_id != run.id:
            continue
        label = sop_signal_label(s.kind)
        if not seen.get(label):
            seen[label] = True
            labels.append(label)
    if labels:
        if len(labels) > 2:
            labels = labels[:2]
        return "最近 1 次 · " + "、".join(labels)
    score = RunScore(run)
    if score == 2:
        return "最近 1 次 · 一次成功，未发现异常"
    if score == 1:
        return "最近 1 次 · 返工后成功"
    if score == 0:
        return "最近 1 次 · 运行失败"
    return "最近 1 次 · 进行中"


NextSOPSleepDuration = next_sop_sleep_duration
IsSOPPolicySleeping = is_sop_policy_sleeping
ApplySOPProposalOutcome = apply_sop_proposal_outcome
WakeSOPPolicy = wake_sop_policy
SOPPreferenceLabels = sop_preference_labels
SOPPreferencePriorityText = sop_preference_priority_text
SOPPreferencePromptGuidance = sop_preference_prompt_guidance
compareRunsByPreference = compare_runs_by_preference
BuildSOPPreferenceFinding = build_sop_preference_finding
RunTokens = run_tokens
NodeTokens = node_tokens
RunToolCalls = run_tool_calls
RunDurationMs = run_duration_ms
NormalizeSOPPreferences = normalize_sop_preferences
NormalizeSOPBatchSize = normalize_sop_batch_size
FormatSOPVersion = format_sop_version
ComputeRunHeuristicScore = compute_run_heuristic_score
computeRunHeuristicScoreFloat = compute_run_heuristic_score_float
smoothDecayScore = smooth_decay_score
SummarizeSOPRuns = summarize_sop_runs
BuildSOPVersions = build_sop_versions
DetermineSOPStage = determine_sop_stage
BuildAssetDiffFile = build_asset_diff_file
BuildSOPChangeFiles = build_sop_change_files
SplitSOPVersionsByAssetHistory = split_sop_versions_by_asset_history
SplitSOPVersionsByAssetHistoryWithScorer = split_sop_versions_by_asset_history_with_scorer
SplitSOPVersionsWithExternalEdits = split_sop_versions_with_external_edits
SplitSOPVersionsWithExternalEditsWithScorer = split_sop_versions_with_external_edits_with_scorer
assetVersionShortTag = asset_version_short_tag
assetVersionChangeNote = asset_version_change_note
compactUnifiedDiff = compact_unified_diff
splitNonEmptyEnd = split_non_empty_end
BuildSOPProblems = build_sop_problems
sopSignalPrefKey = sop_signal_pref_key
sopSignalLabel = sop_signal_label
LastRunSummaryNote = last_run_summary_note