from __future__ import annotations

import inspect
import os
from dataclasses import dataclass, field
from typing import Any

from hhcortex.domain.models import Run, TelemetryEvent, TokenUsage

from .human_context import _new_artifact


def _resolve_gate_on_failure(gate_on_failure: str, fallback: str) -> str:
    try:
        from .node_outcome import resolve_gate_on_failure  # type: ignore[attr-defined]

        return resolve_gate_on_failure(gate_on_failure, fallback)
    except Exception:
        for candidate in (gate_on_failure, fallback):
            value = (candidate or "").strip().lower()
            if value in ("loop", "reject", "fail", "human"):
                return value
        return "fail"


def clarify_process_log(event: TelemetryEvent | None) -> None:
    if event is None:
        return
    if event.category == "verification":
        return
    if event.category != "process" or event.name != "process.finished":
        return
    if event.level == "error":
        event.message = "执行器失败：" + (event.message or "")
        return
    if event.message == "process exited successfully":
        event.message = "执行器退出 0"


def message_usage_key(session_id: str, parent_id: str) -> str:
    return (session_id or "") + "\x00" + (parent_id or "")


def _clone_usage(usage: TokenUsage | None) -> TokenUsage:
    if usage is None:
        return TokenUsage()
    return TokenUsage(
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cache_read_tokens=usage.cache_read_tokens,
        cache_write_tokens=usage.cache_write_tokens,
        total_tokens=usage.total_tokens,
        cost_usd=usage.cost_usd,
        reasoning_tokens=usage.reasoning_tokens,
        context_window=usage.context_window,
        cost_status=usage.cost_status,
        cost_pricing_version=usage.cost_pricing_version,
    )


def apply_message_usage(
    run: Run, nr: Any, session_id: str, parent_id: str, snap: TokenUsage
) -> None:
    if session_id == "":
        session_id = nr.session_id or ""
    if nr.usage_stream_cursors is None:
        nr.usage_stream_cursors = {}
    if nr.usage_pending is None:
        nr.usage_pending = {}
    key = message_usage_key(session_id, parent_id)
    cursor = _clone_usage(nr.usage_stream_cursors.get(key))
    delta = sub_usage(snap, cursor)
    add_usage(cursor, delta)
    nr.usage_stream_cursors[key] = cursor
    pending = _clone_usage(nr.usage_pending.get(session_id))
    add_usage(pending, delta)
    nr.usage_pending[session_id] = pending
    add_usage(run.usage, delta)
    add_usage(nr.usage, delta)
    run.usage.total_tokens = billed_tokens(run.usage)
    nr.usage.total_tokens = billed_tokens(nr.usage)


def apply_final_usage(run: Run, nr: Any, event: TelemetryEvent) -> None:
    session_id = event.session_id or ""
    if session_id == "":
        session_id = nr.session_id or ""
    attrs = event.attributes or {}
    if "usageReported" in attrs and attrs.get("usageReported") is False:
        if event.usage is not None and event.usage.cost_status != "":
            snap = _clone_usage(nr.usage_cursor)
            if session_id != (nr.usage_session_id or ""):
                snap = TokenUsage()
            snap.cost_usd = event.usage.cost_usd
            snap.cost_status = event.usage.cost_status
            apply_usage(run, nr, session_id, snap)
        return
    if session_id != "":
        settle_pending_message_usage(run, nr, "")
    settle_pending_message_usage(run, nr, session_id)
    if event.usage is not None:
        apply_usage(run, nr, session_id, event.usage)


def settle_pending_message_usage(run: Run, nr: Any, session_id: str) -> None:
    pending_map = nr.usage_pending or {}
    if session_id not in pending_map:
        return
    pending = pending_map[session_id]
    for usage in (run.usage, nr.usage):
        status = usage.cost_status
        reduced = sub_usage(usage, pending)
        usage.input_tokens = reduced.input_tokens
        usage.output_tokens = reduced.output_tokens
        usage.cache_read_tokens = reduced.cache_read_tokens
        usage.cache_write_tokens = reduced.cache_write_tokens
        usage.reasoning_tokens = reduced.reasoning_tokens
        usage.cost_usd = reduced.cost_usd
        usage.cost_status = status
        usage.total_tokens = billed_tokens(usage)
    pending_map.pop(session_id, None)
    prefix = message_usage_key(session_id, "")
    for key in list((nr.usage_stream_cursors or {}).keys()):
        if key.startswith(prefix):
            nr.usage_stream_cursors.pop(key, None)


def apply_usage(run: Run | None, nr: Any, session_id: str, snap: TokenUsage) -> None:
    if run is None or nr is None:
        return
    if session_id == "":
        session_id = nr.session_id or ""
    if session_id != "" and (nr.usage_session_id or "") != session_id:
        nr.usage_session_id = session_id
        nr.usage_cursor = TokenUsage()
    delta = sub_usage(snap, nr.usage_cursor)
    if snap.cost_status != "":
        run.usage.cost_status = snap.cost_status
        nr.usage.cost_status = snap.cost_status
    if not usage_has_values(delta):
        nr.usage_cursor = _clone_usage(snap)
        return
    add_usage(run.usage, delta)
    add_usage(nr.usage, delta)
    nr.usage_cursor = _clone_usage(snap)
    run.usage.total_tokens = billed_tokens(run.usage)
    nr.usage.total_tokens = billed_tokens(nr.usage)


def billed_tokens(usage: TokenUsage) -> int:
    return usage.input_tokens + usage.output_tokens


def usage_has_values(usage: TokenUsage) -> bool:
    return (
        usage.input_tokens > 0
        or usage.output_tokens > 0
        or usage.cache_read_tokens > 0
        or usage.cache_write_tokens > 0
        or usage.reasoning_tokens > 0
        or usage.cost_usd != 0
    )


def add_usage(dst: TokenUsage, src: TokenUsage) -> None:
    dst.input_tokens += src.input_tokens
    dst.output_tokens += src.output_tokens
    dst.cache_read_tokens += src.cache_read_tokens
    dst.cache_write_tokens += src.cache_write_tokens
    dst.reasoning_tokens += src.reasoning_tokens
    dst.cost_usd += src.cost_usd


def sub_usage(cur: TokenUsage, prev: TokenUsage | None) -> TokenUsage:
    if prev is None:
        prev = TokenUsage()
    return TokenUsage(
        input_tokens=clamp_non_neg(cur.input_tokens - prev.input_tokens),
        output_tokens=clamp_non_neg(cur.output_tokens - prev.output_tokens),
        cache_read_tokens=clamp_non_neg(cur.cache_read_tokens - prev.cache_read_tokens),
        cache_write_tokens=clamp_non_neg(cur.cache_write_tokens - prev.cache_write_tokens),
        reasoning_tokens=clamp_non_neg(cur.reasoning_tokens - prev.reasoning_tokens),
        cost_usd=cur.cost_usd - prev.cost_usd,
    )


def clamp_non_neg(v: int) -> int:
    return max(v, 0)


def should_self_correct(on_failure: str) -> bool:
    return _resolve_gate_on_failure(on_failure, "") == "loop"


@dataclass
class LoopRetroSignals:
    completed: int = 0
    missing_result: int = 0
    gate_pass: int = 0
    gate_fail: int = 0
    loop_starts: int = 0
    tool_finishes: int = 0
    loop_issues: list[str] = field(default_factory=list)

    @property
    def Completed(self) -> int:
        return self.completed

    @property
    def MissingResult(self) -> int:
        return self.missing_result

    @property
    def GatePass(self) -> int:
        return self.gate_pass

    @property
    def GateFail(self) -> int:
        return self.gate_fail

    @property
    def LoopStarts(self) -> int:
        return self.loop_starts

    @property
    def ToolFinishes(self) -> int:
        return self.tool_finishes

    @property
    def LoopIssues(self) -> list[str]:
        return self.loop_issues


def collect_loop_retro_signals(run: Run, node_id: str) -> LoopRetroSignals:
    s = LoopRetroSignals()
    for event in run.telemetry or []:
        if event.node_id != node_id:
            continue
        source_layer = getattr(getattr(event, "source", None), "layer", "") or ""
        if event.name == "agent.completed":
            s.completed += 1
        elif (
            event.category == "process"
            and event.name == "process.finished"
            and source_layer == "executor"
            and "失败" not in (event.message or "")
        ):
            if s.completed == 0:
                s.missing_result += 1
        elif event.category == "verification" and event.name == "process.finished" and event.level != "error":
            s.gate_pass += 1
        elif event.category == "verification" and event.name == "process.finished" and event.level == "error":
            s.gate_fail += 1
        elif event.name == "agent.loop":
            s.loop_starts += 1
            s.loop_issues.append("- Loop：" + (event.message or ""))
        elif event.category == "tool" and event.name == "tool.call" and event.phase == "finish":
            s.tool_finishes += 1
    return s


def build_loop_retro(
    run: Run, node_id: str, iterations: int, last_err: BaseException | str | None, on_failure: str
) -> str:
    err_text = str(last_err) if last_err is not None else ""
    parts: list[str] = []
    parts.append(f"# Loop 复盘 — `{node_id}`\n\n")
    parts.append(f"- 自修正轮次：{iterations}\n")
    if last_err is not None:
        parts.append(f"- 最终结果：未通过\n- 最后错误：`{err_text.replace(chr(10), ' ')}`\n\n")
    else:
        parts.append("- 最终结果：通过\n\n")
    signals = collect_loop_retro_signals(run, node_id)
    issues = list(signals.loop_issues)
    if signals.missing_result > 0:
        if last_err is not None and "without a terminal result" in err_text:
            issues.append(
                "- 执行器退出 0，但 stream-json 没有 `type:result` / `agent.completed`"
                "（协议中断，不是门禁失败，也不要先当成 max-turns）"
            )
        else:
            issues.append("- 执行器有退出 0 但没有 `agent.completed`（可能撞 max-turns / 协议中断）")
    if last_err is not None and on_failure == "reject":
        issues.append("- 按门禁 onFailure=reject：打回上游，不在本节点自修正")
    elif last_err is not None and on_failure == "fail":
        issues.append("- 按门禁 onFailure=fail：本节点失败")
    elif last_err is not None and on_failure == "human":
        issues.append("- 按门禁 onFailure=human：转人工确认")
    if last_err is not None and "without a terminal result" in err_text:
        issues.append(
            "- 沙箱里可能已经写了报告，但节点在登记交付物前就被判失败，所以页面上往往只剩 loop-retro"
        )
    elif last_err is not None and "No such file" in err_text:
        issues.append("- 产物未落地或会话提前结束")
    parts.append(
        "## 信号\n\n"
        f"- agent.completed：{signals.completed}\n"
        f"- 门禁通过 / 失败：{signals.gate_pass} / {signals.gate_fail}\n"
        f"- 工具调用（finish）：{signals.tool_finishes}\n"
        f"- 进入自修正：{signals.loop_starts}\n\n"
    )
    parts.append("## 问题\n\n")
    if not issues:
        parts.append("- 本节点未发现需要改 Loop 的异常。\n")
    else:
        parts.append("\n".join(issues) + "\n")
    parts.append("\n## 建议\n\n")
    if last_err is not None and on_failure == "reject":
        parts.append("- 按页面配置打回上游，不要再开自修正。\n")
    elif last_err is not None and on_failure == "fail":
        parts.append("- 按页面配置结束本节点为失败。\n")
    elif last_err is not None and on_failure == "human":
        parts.append("- 按页面配置转人工确认。\n")
    elif last_err is not None and on_failure == "loop":
        parts.append("- 自修正轮次已用尽。若应直接打回或失败，到页面改这条门禁的失败策略。\n")
    elif last_err is not None and "without a terminal result" in err_text:
        parts.append(
            "- 缺 `type:result` 时应交给门禁核对产物，而不是按节点失败整链打回；"
            "工具次数远低于 `--max-turns` 时不要写成撞轮次。\n"
        )
    else:
        parts.append("- 失败策略只认门禁 onFailure（loop / reject / fail / human），在 Studio 里改，保存即写库。\n")
    return "".join(parts)


class ObservabilityMixin:
    """Engine methods for observability output."""

    async def attach_loop_retro(
        self,
        run_id: str,
        node_id: str,
        workspace: str,
        iterations: int,
        last_err: BaseException | str | None,
        on_failure: str,
    ) -> None:
        if last_err is None and iterations <= 1:
            return
        live = await self.repo.runs.run(run_id)
        if live is None:
            return
        attempt = 0
        nr = (live.nodes or {}).get(node_id)
        if nr is not None:
            attempt = nr.attempt
        body = build_loop_retro(live, node_id, iterations, last_err, on_failure).encode("utf-8")
        rel = ".agentflow/loop-retro-" + node_id + ".md"
        if workspace:
            try:
                os.makedirs(os.path.join(workspace, ".agentflow"), mode=0o755, exist_ok=True)
                with open(os.path.join(workspace, ".agentflow", "loop-retro-" + node_id + ".md"), "wb") as fh:
                    fh.write(body)
                try:
                    os.chmod(os.path.join(workspace, ".agentflow", "loop-retro-" + node_id + ".md"), 0o644)
                except OSError:
                    pass
            except OSError:
                pass
        artifact = _new_artifact(
            run_id, node_id, attempt, "loop-retro", rel, "text/markdown", body
        )

        async def mutate(r: Run) -> None:
            r.artifacts = list(r.artifacts or []) + [artifact]

        updated = await self.update_run_at(run_id, False, mutate)
        if not updated:
            return
        observation = TelemetryEvent(
            category="artifact",
            name="artifact.published",
            phase="finish",
            message="loop-retro",
            attributes={
                "artifactId": artifact.id,
                "path": rel,
                "mediaType": artifact.media_type,
                "size": artifact.size,
            },
        )
        observed = self.observe(run_id, node_id, observation)
        if inspect.isawaitable(observed):
            await observed


__all__ = [
    "LoopRetroSignals",
    "ObservabilityMixin",
    "add_usage",
    "apply_final_usage",
    "apply_message_usage",
    "apply_usage",
    "billed_tokens",
    "build_loop_retro",
    "clamp_non_neg",
    "clarify_process_log",
    "collect_loop_retro_signals",
    "message_usage_key",
    "settle_pending_message_usage",
    "should_self_correct",
    "sub_usage",
    "usage_has_values",
]