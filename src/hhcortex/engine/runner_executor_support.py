"""Runner executor capability checks."""

from __future__ import annotations

from typing import Any

from hhcortex import apperr
from hhcortex.domain.models import ExecutorDefinition
from hhcortex.domain.runner import runner_supports_provider

from ._common import maybe_await, repo_call


def _cmp_or(*values: str) -> str:
    for value in values:
        if value:
            return value
    return ""


def _built_in_executors() -> list[ExecutorDefinition]:
    try:
        from hhcortex.repo import catalog as catalog_mod

        getter = getattr(catalog_mod, "built_in_executors", None)
        if callable(getter):
            return list(getter() or [])
    except Exception:
        pass
    return []


def runner_enabled_clis(runner: Any) -> list[ExecutorDefinition]:
    """List the built-in CLIs a machine reports as enabled."""
    out: list[ExecutorDefinition] = []
    for ex in _built_in_executors():
        kind = getattr(ex, "kind", "") or ""
        if kind and runner_supports_provider(runner, kind):
            out.append(ex)
    return out


def runner_cli_hint(runner: Any) -> str:
    enabled = runner_enabled_clis(runner)
    if not enabled:
        return "这台机器没有启用任何 CLI，请先在执行机器上安装并启用，或改用其他执行机器"
    names = [getattr(ex, "name", "") or "" for ex in enabled]
    return (
        "这台机器已启用："
        + "、".join(names)
        + "。请在机器上启用所需 CLI，或为角色改选已启用的 CLI"
    )


def runner_executor_mismatch(
    runner: Any, ex: ExecutorDefinition | None, step: str
) -> apperr.AppError | None:
    """Explain why step cannot run ex on runner, or None when enabled."""
    kind = (getattr(ex, "kind", "") or "") if ex is not None else ""
    if kind == "" or kind == "mock" or runner_supports_provider(runner, kind):
        return None
    ex_name = (getattr(ex, "name", "") or "") if ex is not None else ""
    runner_name = getattr(runner, "name", "") or ""
    runner_id = getattr(runner, "id", "") or ""
    return apperr.new(
        apperr.Kind.CONFLICT,
        f"「{step}」使用 {_cmp_or(ex_name, kind)}，但执行机器「{_cmp_or(runner_name, runner_id)}」"
        f"未启用该 CLI。{runner_cli_hint(runner)}",
    )


def runner_without_cli_error(step: str, runner: Any) -> apperr.AppError:
    runner_name = getattr(runner, "name", "") or ""
    runner_id = getattr(runner, "id", "") or ""
    return apperr.new(
        apperr.Kind.CONFLICT,
        f"「{step}」跟随责任人的默认执行器，但执行机器「{_cmp_or(runner_name, runner_id)}」"
        "没有启用任何 CLI。请先在执行机器上安装并启用 CLI，或改用其他执行机器",
    )


class RunnerExecutorSupportMixin:
    """Engine methods for runner executor support."""

    async def require_runner_executors(self, wf: Any, ec: Any) -> None:
        if not getattr(ec, "workflow_runner_pinned", False):
            return
        runner_id = getattr(ec, "execution_runner_id", "") or ""
        if runner_id == "":
            return
        try:
            runner = await repo_call(self.repo, "runner", runner_id, domain="runners")
        except Exception:
            runner = None
        # Until a machine reports its runtimes, dispatch performs the check.
        if runner is None or not len(getattr(runner, "runtimes", None) or []):
            return
        defaults: Any = None

        async def visit(step: str, ex: ExecutorDefinition, follows_default: bool) -> None:
            nonlocal defaults
            if not follows_default:
                mismatch = runner_executor_mismatch(runner, ex, step)
                if mismatch is not None:
                    raise mismatch
                return
            if defaults is None:
                access = await maybe_await(self.sop_executor_access(ec))
                defaults = await maybe_await(access.defaults())
            if (getattr(defaults, "executor", "") or "") == "" and not runner_enabled_clis(
                runner
            ):
                raise runner_without_cli_error(step, runner)
            return

        project_id = getattr(ec, "project_id", "") or getattr(wf, "project_id", "") or ""
        await maybe_await(self.walk_runner_agent_steps(wf, project_id, visit))
        return


__all__ = [
    "RunnerExecutorSupportMixin",
    "runner_cli_hint",
    "runner_enabled_clis",
    "runner_executor_mismatch",
    "runner_without_cli_error",
]