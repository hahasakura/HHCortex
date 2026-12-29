"""HHCortex engine package.

``Engine`` is composed from every sibling ``*Mixin`` module by
``hhcortex.engine.engine``; pure helpers stay on their module and the most
used ones are re-exported lazily here for package-level imports.
"""

from __future__ import annotations

import importlib
from typing import Any

_ENGINE_EXPORTS = (
    "Engine",
    "ERR_EXECUTION_DISABLED",
    "ErrExecutionDisabled",
    "ExecutionDisabledError",
    "New",
    "createEngine",
    "create_engine",
    "new",
    "new_engine",
)

# symbol -> sibling module that owns the pure helper
_MODULE_EXPORTS: dict[str, str] = {
    # conversation workspace tokens / run workspace ownership
    "workspace_run_id": "workspace_owner",
    "with_conversation_workspace_token": "conversation_workspace",
    "conversation_workspace_token": "conversation_workspace",
    "shares_workspace": "workspace_owner",
    # lifecycle helpers
    "FINISH_OTHER": "lifecycle",
    "FINISH_FAILED_NODE": "lifecycle",
    "FINISH_ALL_SINKS_SKIPPED": "lifecycle",
    "ALL_SINKS_SKIPPED_MESSAGE": "lifecycle",
    "PIPELINE_FAILED_MESSAGE": "lifecycle",
    "is_script_node": "lifecycle",
    "continuing_interrupted_attempt": "lifecycle",
    "reset_node_for_resume": "lifecycle",
    "reset_in_flight_nodes_for_resume": "lifecycle",
    "settle_status_for_completed_graph": "lifecycle",
    "scheduled_integrate_pending": "lifecycle",
    "can_settle_unowned": "lifecycle",
    "orphan_settle_status": "lifecycle",
    # execution scope
    "ExecutionTarget": "execution_scope",
    "EXECUTION_SCOPE_RUN": "execution_scope",
    "EXECUTION_SCOPE_REPOSITORIES": "execution_scope",
    "normalize_execution_scope": "execution_scope",
    "execution_targets": "execution_scope",
    "execute_for_targets": "execution_scope",
    "bind_execution_target": "execution_scope",
    "execution_target_sink": "execution_scope",
    "shell_single_quote": "execution_scope",
    "repository_base_branch": "execution_scope",
    "writable_work_branch": "execution_scope",
    "work_branch_manifest": "execution_scope",
    # observability helpers
    "apply_message_usage": "observability",
    "apply_final_usage": "observability",
    "apply_usage": "observability",
    "settle_pending_message_usage": "observability",
    "message_usage_key": "observability",
    "billed_tokens": "observability",
    "sub_usage": "observability",
    "add_usage": "observability",
    "clamp_non_neg": "observability",
    "should_self_correct": "observability",
    "collect_loop_retro_signals": "observability",
    "build_loop_retro": "observability",
    "clarify_process_log": "observability",
    # prompt helpers
    "prompt_repository_line": "prompt",
    "upstream_node_outputs": "prompt",
    "compile_task_prompt": "prompt",
    "apply_prompt_placeholders": "prompt",
    "render_prompt_spec": "prompt",
    "render_prompt_with_store": "prompt",
    # workflow graph/routing
    "workflow_for_run": "workflow_graph",
    "validate": "workflow_graph",
    "validate_node": "workflow_graph",
    "ready_nodes": "workflow_graph",
    "all_succeeded": "workflow_graph",
    "has_failed": "workflow_graph",
    "has_waiting": "workflow_graph",
    "decide_node_route": "workflow_routing",
    "decide_route": "workflow_routing",
    "validate_routing": "workflow_routing",
    "validate_workflow_routing": "workflow_routing",
    "workflow_routing_warnings": "workflow_routing",
    "normalize_workflow_routing_edge_ids": "workflow_routing",
    # observation ingress
    "PendingObservation": "engine_observe",
    "observation_activity": "engine_observe",
    "pending_observation_run_ids": "engine_observe",
    # node outcome guards
    "should_commit_node_outcome": "node_outcome",
}


def __getattr__(name: str) -> Any:
    if name in _ENGINE_EXPORTS:
        engine_module = importlib.import_module(".engine", __name__)
        value = getattr(engine_module, name)
        globals()[name] = value
        return value
    mod_name = _MODULE_EXPORTS.get(name)
    if mod_name is not None:
        module = importlib.import_module(f".{mod_name}", __name__)
        try:
            value = getattr(module, name)
        except AttributeError as exc:
            raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
        globals()[name] = value
        return value
    # Support ``from hhcortex.engine import <submodule>``.
    try:
        module = importlib.import_module(f".{name}", __name__)
    except ImportError as exc:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}") from exc
    globals()[name] = module
    return module


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(_ENGINE_EXPORTS) | set(_MODULE_EXPORTS))


__all__ = sorted(set(_ENGINE_EXPORTS) | set(_MODULE_EXPORTS))  # noqa: PLE0605 - lazy exports