"""Mock executor provider built into the runtime."""

from __future__ import annotations

import asyncio
import json

from hhcortex.domain.models import AINotificationContent, TelemetryEvent

from .protocol import PROTOCOL_GENERIC, make_protocol_adapter
from .provider import BaseProvider


class mock_provider(BaseProvider):
    def __init__(self) -> None:
        super().__init__(kind="mock", parser=PROTOCOL_GENERIC, adapter="generic-json-v1")

    def kind(self) -> str:
        return "mock"

    Kind = kind

    def protocol(self, ex, sink):
        return make_protocol_adapter(ex, sink, PROTOCOL_GENERIC, "generic-json-v1")

    Protocol = protocol

    async def run_builtin(self, ctx, agent, prompt: str, sink) -> tuple[str, bool, BaseException | None]:
        session_id = "mock-" + str(getattr(agent, "id", "") or "")
        for message in ("读取 Agent 定义与技能清单", "分析任务和约束", "生成结果并提交验证"):
            if ctx is not None:
                from hhcortex.runner.client import wait_context

                if not await wait_context(ctx, 0.24):
                    return "", True, RuntimeError("context canceled")
            else:
                await asyncio.sleep(0.24)
            if sink is not None:
                sink(
                    TelemetryEvent(
                        category="lifecycle",
                        name="agent.progress",
                        phase="progress",
                        provider="mock",
                        session_id=session_id,
                        message=message,
                    )
                )
        name = str(getattr(agent, "name", "") or "")
        if "# 分享通知内容" in (prompt or ""):
            content = AINotificationContent(
                title="本地通知模拟结果",
                summary="模拟节点已执行；未调用真实模型。",
                body="这是本地模拟执行结果，用于验证消息结构、人工确认和 Bot 通知联动。实际任务状态以平台显示为准。",
                simulated=True,
            )
            raw = json.dumps(content.to_wire(), ensure_ascii=False, separators=(",", ":"))
            return name + "已完成模拟执行。\n\n```notification\n" + raw + "\n```", True, None
        return f"{name} 已完成任务：{prompt}", True, None

    RunBuiltin = run_builtin


__all__ = ["mock_provider"]