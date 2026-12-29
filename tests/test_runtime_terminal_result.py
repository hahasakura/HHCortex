"""Protocol terminal result, max-turns classification, and visible output tests.

Overlaps kept alongside existing tests:

- ``executor_reported_error`` is already exercised in ``test_runtime_providers_core.py::test_runner_output_helpers_and_errors``.
- ``visible_output`` is already exercised in ``test_runtime_providers_edges.py`` (CodeBuddy background stream output).
- ``new_protocol_adapter`` is also used by ``test_runtime_core_cases.py``; this file keeps the terminal-result scenarios intact.

Implementation adaptations:

- The adapter is resolved through ``new_protocol_adapter`` for a CodeBuddy executor.
- ``ProtocolObserver`` takes an executor and sink, so the test builds one and assigns the populated adapter before checking ``sop_result_error``.
"""

from __future__ import annotations

from hhcortex.domain.models import ExecutorDefinition
from hhcortex.runtime.protocol import (
    ProtocolAdapter,
    ProtocolObserver,
    new_protocol_adapter,
)
from hhcortex.runtime.runner import (
    ErrMaxTurns,
    executor_reported_error,
    is_max_turns_budget,
)


def _codebuddy_adapter() -> ProtocolAdapter:
    executor = ExecutorDefinition(kind="codebuddy", protocol="stream-json")
    return new_protocol_adapter(executor, None)


def _text(value: str) -> dict[str, object]:
    return {"type": "text", "text": value}


def _tool_use(
    name: str, tool_id: str = "t1", input_value: dict[str, object] | None = None
) -> dict[str, object]:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": input_value or {}}


def _assistant(
    *blocks: dict[str, object],
    session_id: str = "",
    model: str = "",
) -> dict[str, object]:
    message: dict[str, object] = {"role": "assistant", "content": list(blocks)}
    if model:
        message["model"] = model
    event: dict[str, object] = {"type": "assistant", "message": message}
    if session_id:
        event["session_id"] = session_id
    return event


def test_handle_claude_stream_missing_result_does_not_mark_failed() -> None:
    adapter = _codebuddy_adapter()
    adapter.handle_claude_stream(
        {
            "type": "assistant",
            "session_id": "s1",
            "message": {
                "model": "test",
                "content": [{"type": "text", "text": "done"}],
            },
        }
    )
    assert not adapter.finished()
    assert adapter.result_value() == ""
    assert adapter.visible_output() == "done"


def test_is_max_turns_budget() -> None:
    assert not is_max_turns_budget("", "", None)
    assert not is_max_turns_budget("", "401 Unauthorized", None)
    assert is_max_turns_budget("Max turns (120) exceeded", "", None)
    assert is_max_turns_budget("", "Max turns (180) exceeded", None)
    assert not is_max_turns_budget("boom", "", None)
    assert not is_max_turns_budget("", "", RuntimeError("exit 1"))
    err = executor_reported_error("", "401 Unauthorized")
    assert "401 Unauthorized" in str(err)


def test_handle_claude_stream_result_marks_completed() -> None:
    adapter = _codebuddy_adapter()
    adapter.handle_claude_stream({"type": "result", "result": "ok", "is_error": False})
    assert adapter.finished()
    assert adapter.result_value() == "ok"
    assert adapter.visible_output() == "ok"


def test_visible_output_prefers_terminal_result_over_assistant_envelope() -> None:
    adapter = _codebuddy_adapter()
    adapter.handle_claude_stream(_assistant(_text("intermediate")))
    adapter.handle_claude_stream(_assistant(_text("最终结论"), _tool_use("bash", "t1")))
    assert adapter.visible_output() == "最终结论"
    adapter.handle_claude_stream(
        {"type": "result", "result": "final answer", "is_error": False}
    )
    assert adapter.visible_output() == "final answer"


def test_visible_output_preserves_pre_gate_cited_report_over_short_closing() -> None:
    adapter = _codebuddy_adapter()
    report = "# 知识库验收报告\n\n核心结论来自玄武-2026 [[knowledge:ev_abc123_1]]。"
    adapter.handle_claude_stream(_assistant(_text(report)))
    adapter.handle_claude_stream(
        _assistant(
            _tool_use(
                "mcp__agentflow-gate__submit_gate_result",
                "gate-1",
                {"decision": "pass", "reason": "ok"},
            )
        )
    )
    adapter.handle_claude_stream(_assistant(_text("节点终态已提交为 pass。")))
    adapter.handle_claude_stream(
        {"type": "result", "result": "节点终态已提交为 pass。", "is_error": False}
    )
    assert adapter.visible_output() == report


def test_visible_output_does_not_leak_intermediate_chatter_or_mask_failure() -> None:
    # 1. Intermediate chatter with a citation followed by an uncited pre-gate
    # conclusion must not revert to chatter.
    adapter = _codebuddy_adapter()
    adapter.handle_claude_stream(
        _assistant(_text("我先查到了 [[knowledge:ev_old_1]]，下面改代码。"))
    )
    adapter.handle_claude_stream(
        _assistant(
            _text("代码已修改并通过单测。"),
            _tool_use(
                "submit_gate_result",
                "gate-1",
                {"decision": "pass", "reason": "ok"},
            ),
        )
    )
    adapter.handle_claude_stream(
        {"type": "result", "result": "全部完成。", "is_error": False}
    )
    assert adapter.visible_output() == "全部完成。"

    # 2. Failed result must never be masked by pre-gate cited output.
    failed_adapter = _codebuddy_adapter()
    failed_adapter.handle_claude_stream(
        _assistant(
            _text("结论 [[knowledge:ev_fail_1]]"),
            _tool_use("submit_gate_result", "gate-2"),
        )
    )
    failed_adapter.handle_claude_stream(
        {"type": "result", "result": "Max turns (120) exceeded", "is_error": True}
    )
    assert failed_adapter.visible_output() == "Max turns (120) exceeded"
    observer = ProtocolObserver(
        ExecutorDefinition(kind="codebuddy", protocol="stream-json"), None
    )
    observer.adapter = failed_adapter
    assert observer.sop_result_error() is ErrMaxTurns

    # 3. Inline code marker does not count as a real citation.
    code_adapter = _codebuddy_adapter()
    code_adapter.handle_claude_stream(
        _assistant(
            _text("示例：`[[knowledge:ev_code_1]]`"),
            _tool_use("submit_gate_result", "gate-3"),
        )
    )
    code_adapter.handle_claude_stream(
        {"type": "result", "result": "最终回复", "is_error": False}
    )
    assert code_adapter.visible_output() == "最终回复"

    # 4. Substantial new post-gate conclusion must not be masked by pre-gate
    # cited output.
    long_post_gate = (
        "这是门禁提交后补充的完整排障分析与修复报告，不包含知识库引用但属于实质性终态输出。" * 4
    )
    post_gate_adapter = _codebuddy_adapter()
    post_gate_adapter.handle_claude_stream(
        _assistant(
            _text("前序引用 [[knowledge:ev_pre_1]]"),
            _tool_use("submit_gate_result", "gate-4"),
        )
    )
    post_gate_adapter.handle_claude_stream(
        {"type": "result", "result": long_post_gate, "is_error": False}
    )
    assert post_gate_adapter.visible_output() == long_post_gate