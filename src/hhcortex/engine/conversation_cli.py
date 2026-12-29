"""Conversation Git read and CLI execution leases."""

from __future__ import annotations

from hhcortex.domain.models import RunnerWorkspaceRequest, WorkflowDefinition
from hhcortex.domain.run import run_has_active_node

from ._common import maybe_await, repo_call


class _SandboxContext(dict):
    """Small context carrier used when runtime sandbox Git binding is absent."""

    def __init__(self, source=None):
        if isinstance(source, dict):
            super().__init__(source)
        elif source is not None and hasattr(source, "values") and isinstance(source.values, dict):
            super().__init__(source.values)
        else:
            super().__init__()
        self.sandbox = None
        self.sandbox_git_credentials = None

    def get(self, key, default=None):
        if key == "sandbox":
            return self.sandbox
        return super().get(key, default)

    def with_value(self, key, value):
        out = _SandboxContext(self)
        setattr(out, key, value)
        if key == "sandbox":
            out["sandbox"] = value
        return out


def _with_sandbox_git(ctx, sandbox, credentials):
    for module_name in ("hhcortex.runtime.sandbox", "hhcortex.runtime.core"):
        try:
            module = __import__(module_name, fromlist=["with_sandbox_git"])
            fn = getattr(module, "with_sandbox_git", None)
            if callable(fn):
                return fn(ctx, sandbox, credentials)
        except Exception:
            continue
    if hasattr(ctx, "with_value"):
        out = ctx.with_value("sandbox", sandbox).with_value("sandbox_git_credentials", credentials)
        return out
    out = _SandboxContext(ctx)
    out.sandbox = sandbox
    out.sandbox_git_credentials = credentials
    return out


class ConversationCliMixin:
    async def conversation_git_read_context(self, ctx, run):
        env = await maybe_await(self.acquire_conversation_environment(ctx, run))
        if isinstance(env, tuple) and len(env) == 2:
            env, err = env
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        from hhcortex.runtime.core import RunCredentials

        return _with_sandbox_git(ctx, getattr(env, "sandbox", env), RunCredentials()), None

    async def bind_conversation_git_read(self, run, request: RunnerWorkspaceRequest) -> None:
        spec = await maybe_await(self.runner_sandbox_spec(run))
        request.run_kind = run.kind
        request.sandbox = spec
        request.workflow = WorkflowDefinition(id=run.workflow_id)

    async def acquire_conversation_cli(self, ctx, ident: str, root: str):
        run = await repo_call(self.repo, "run_state", ident, domain="runs")
        if run is None:
            raise RuntimeError("工作区不存在")
        env = await maybe_await(self.acquire_conversation_environment(ctx, run))
        if isinstance(env, tuple) and len(env) == 2:
            env, err = env
            if err is not None:
                raise err if isinstance(err, BaseException) else RuntimeError(str(err))
        lock = getattr(env, "node_mu", None)
        if lock is not None:
            await lock.acquire()
        try:
            terminals = getattr(self, "workspace_terminals", None)
            has_terminal = False
            if terminals is not None:
                checker = getattr(terminals, "has_run_scope", None)
                if callable(checker):
                    has_terminal = bool(checker(ident))
                elif hasattr(terminals, "has_run_scope"):
                    has_terminal = bool(terminals.has_run_scope(ident))
            if (
                int(getattr(env, "active_executions", 0) or 0) > 0
                or run_has_active_node(run)
                or has_terminal
            ):
                raise RuntimeError("工作区仍有执行或终端占用，请结束后重试")
            try:
                from hhcortex.runtime.conversation_sandbox import configure_conversation_sandbox

                await maybe_await(configure_conversation_sandbox(ctx, env.sandbox, root))
                await maybe_await(self.prepare_local_environment(ctx, run, env))
            except Exception:
                raise
            env.active_executions = int(getattr(env, "active_executions", 0) or 0) + 1
        except Exception:
            if lock is not None:
                lock.release()
            raise
        if lock is not None:
            lock.release()

        def release() -> None:
            env.active_executions = max(0, int(getattr(env, "active_executions", 0) or 0) - 1)

        return env.sandbox, release


ConversationGitReadContext = ConversationCliMixin.conversation_git_read_context
BindConversationGitRead = ConversationCliMixin.bind_conversation_git_read
AcquireConversationCLI = ConversationCliMixin.acquire_conversation_cli


__all__ = [
    "AcquireConversationCLI",
    "BindConversationGitRead",
    "ConversationCliMixin",
    "ConversationGitReadContext",
]