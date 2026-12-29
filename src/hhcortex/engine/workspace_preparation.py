"""Workspace environment preparation and terminal launch."""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
from typing import Any

from hhcortex.domain.constants import (
    ExecutionModeCloud,
    RunnerVersionConversationWorkspace,
    RunnerVersionWorkspaceOwnerPreparation,
    RunnerVersionWorkspacePreparation,
    RunnerWorkspaceLayoutShared,
    RunnerWorkspaceOperationPreparationRecord,
    RunnerWorkspaceOperationPreparationStatus,
    RunnerWorkspaceOperationPrepare,
    RunnerWorkspaceOperationTerminal,
    SandboxDriverDocker,
)
from hhcortex.domain.models import (
    AgentAssetBundle,
    Run,
    RunnerInvocation,
    RunnerWorkspaceRequest,
)
from hhcortex.domain.run import (
    run_has_active_node,
    run_is_workspace,
    run_repository_contexts,
    run_uses_conversation_workspace,
)
from hhcortex.domain.runner import (
    runner_filter_git_http_credentials,
    runner_invocation_git_ssh_remotes,
    runner_supports_conversation_workspace,
    runner_supports_workspace_owner_preparation,
    runner_supports_workspace_preparation,
)
from hhcortex.repo.errors import WorkspaceInUseError
from hhcortex.runtime.git_workspace_tools import refresh_workspace_git_tools
from hhcortex.runtime.mcp_provision import provision_mcp_assets
from hhcortex.runtime.privileged_sandbox import with_privileged_sandbox_setting
from hhcortex.runtime.provider import merge_sandbox_requirements, provider_requirements
from hhcortex.runtime.repository_cache import native_sandbox_driver
from hhcortex.runtime.workspace_git import with_sandbox_git
from hhcortex.runtime.workspace_preparation import (
    WorkspacePreparationStatus,
    ensure_workspace_preparation,
    preparation_nodes,
    read_workspace_preparation_status,
    record_workspace_preparation,
    workspace_preparation_reusable,
    workspace_preparation_trivial,
    workspace_preparation_workflow,
)
from hhcortex.runtime.workspace_terminal import TerminalGitCredentials, TerminalResult
from hhcortex.runtime.workspace_terminal_sandbox import read_sandbox_environment_identity

from ._common import is_zero_time, maybe_await, repo_call
from .git_auth import ssh_repository_urls
from .workspace_busy import runner_workspace_response_error
from .workspace_owner import shares_workspace, workspace_run_id

_PREPARATION_EVENT_NAMES = (
    "workspace.preparation.started",
    "workspace.preparation.completed",
    "workspace.preparation.failed",
)

_OUTPUT_LIMIT = 32 << 10


def _zero_status() -> WorkspacePreparationStatus:
    return WorkspacePreparationStatus(status="", steps=[])


def _failed_status(error: BaseException | str) -> WorkspacePreparationStatus:
    return WorkspacePreparationStatus(status="failed", error=str(error), steps=[])


def _unprepared_status(error: str = "") -> WorkspacePreparationStatus:
    out = WorkspacePreparationStatus(status="unprepared", steps=[])
    out.error = error
    return out


def _ready_status() -> WorkspacePreparationStatus:
    return WorkspacePreparationStatus(status="ready", steps=[])


def _unwrap_result(value: Any) -> tuple[Any, BaseException | None]:
    if isinstance(value, tuple) and len(value) == 2:
        item, err = value
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return item, err
    if isinstance(value, tuple) and len(value) == 3:
        item, _extra, err = value
        if err is not None and not isinstance(err, BaseException):
            err = RuntimeError(str(err))
        return item, err
    return value, None


def _event_field(event: Any, name: str) -> str:
    if isinstance(event, dict):
        return str(event.get(name) or "")
    return str(getattr(event, name, "") or "")


async def _acquire_env_lock(lock: Any) -> Any:
    if lock is None:
        return None
    acquire = getattr(lock, "acquire", None)
    if callable(acquire):
        result = acquire()
        if inspect.isawaitable(result):
            await result
        return lock
    enter = getattr(lock, "__enter__", None)
    if callable(enter):
        enter()
        return lock
    return None


def _release_env_lock(lock: Any) -> None:
    if lock is None:
        return
    release = getattr(lock, "release", None)
    if callable(release):
        release()
        return
    exit_fn = getattr(lock, "__exit__", None)
    if callable(exit_fn):
        exit_fn(None, None, None)


def _try_acquire_env_lock(lock: Any) -> bool:
    if lock is None:
        return True
    try_lock = getattr(lock, "try_lock", None)
    if callable(try_lock):
        try:
            return bool(try_lock())
        except Exception:
            return False
    inner = getattr(lock, "_lock", None)
    inner_acquire = getattr(inner, "acquire", None)
    if callable(inner_acquire):
        try:
            return bool(inner_acquire(blocking=False))
        except TypeError:
            return False
        except Exception:
            return False
    return True


async def _read_environment_identity(ctx: Any, sandbox: Any) -> tuple[str, BaseException | None]:
    try:
        epoch = await maybe_await(read_sandbox_environment_identity(ctx, sandbox))
        return str(epoch or ""), None
    except BaseException as exc:
        return "", exc


def _platform_privileged_lookup(engine: Any) -> Any:
    async def lookup(_ctx: Any) -> bool:
        try:
            return bool(
                await repo_call(
                    getattr(engine, "repo", None),
                    "platform_runner_privileged_sandbox",
                    domain="runners",
                )
            )
        except Exception:
            return False

    return lookup


def workspace_preparation_plan(run: Any) -> Any:
    """Only scripts that already succeeded can be replayed to rebuild."""
    snapshot = getattr(run, "workflow_snapshot", None)
    wf = workspace_preparation_workflow(snapshot)
    wf = copy.copy(wf)
    wf.nodes = [copy.copy(node) for node in (getattr(wf, "nodes", None) or [])]
    states = getattr(run, "nodes", None) or {}
    for node in wf.nodes:
        if not getattr(node, "run_on_workspace_rebuild", False):
            continue
        state = states.get(getattr(node, "id", ""))
        if state is None or getattr(state, "status", "") != "succeeded":
            node.run_on_workspace_rebuild = False
    wf.collaboration_mode = ""
    wf.sop_checkpoint = None
    return wf


def workspace_can_refresh_repositories(run: Any) -> bool:
    if shares_workspace(run):
        return False
    wf = workspace_preparation_workflow(getattr(run, "workflow_snapshot", None))
    preparation = {getattr(node, "id", "") for node in preparation_nodes(wf)}
    for node_id, node in (getattr(run, "nodes", None) or {}).items():
        if node is not None and int(getattr(node, "attempt", 0) or 0) > 0 and node_id not in preparation:
            return False
    return True


async def workspace_conversation_requirements(
    store: Any,
    wf: Any,
    codex_login_relay: bool,
) -> tuple[Any, BaseException | None]:
    """Requirements for a settled workflow whose role may be gone from catalog."""
    from .assets import workflow_agent
    from .sop_executors import workflow_node_executor

    items: list[Any] = []
    for node in getattr(wf, "nodes", None) or []:
        if getattr(node, "type", "") != "agent":
            continue
        try:
            agent = await maybe_await(workflow_agent(store, wf, getattr(node, "agent_id", "")))
        except Exception:
            agent = None
        if agent is None:
            continue
        try:
            executor = await maybe_await(workflow_node_executor(store, wf, node, agent))
            executor, err = _unwrap_result(executor)
            if err is not None:
                continue
        except Exception:
            continue
        kind = getattr(executor, "kind", "") or ""
        requirements = provider_requirements(kind)
        requirements.runner_login_relay = bool(codex_login_relay and kind == "codex")
        items.append(requirements)
    return merge_sandbox_requirements(*items), None


class WorkspacePreparationMixin:
    """Engine methods for workspace preparation."""

    async def run_uses_native_sandbox(self, run: Any) -> bool:
        try:
            profile, _resources, err = await maybe_await(self.workspace_sandbox_profile(run))
        except Exception:
            return False
        if err is not None:
            return False
        driver = getattr(profile, "driver", "") or ""
        return native_sandbox_driver(driver)

    RunUsesNativeSandbox = run_uses_native_sandbox

    async def acquire_conversation_environment(
        self, ctx: Any, run: Any
    ) -> tuple[Any, BaseException | None]:
        latest = await self.repo.runs.run_state(getattr(run, "id", ""))
        if latest is not None:
            run = latest
        runner_id = await maybe_await(self.default_execution_runner(run))
        if await maybe_await(self.foreign_workspace_bind(run)) or (runner_id or "") != "":
            return None, RuntimeError("工作区属于其他执行实例")
        if not is_zero_time(getattr(run, "workspace_cleaned_at", None)):
            meta = await repo_call(self.repo, "workspace_checkpoint", run.id, domain="runs")
            if meta is not None and getattr(meta, "saved_at", None) is not None:
                return None, RuntimeError("工作区已回收，请先恢复快照后再打开环境")
        with self.run_env_mu:
            env = self.run_envs.get(run.id)
        if env is not None:
            env.set_credentials(await maybe_await(self.resolve_run_credentials(run)))
            return env, None
        try:
            profile, resources, profile_err = await maybe_await(self.workspace_sandbox_profile(run))
        except Exception as exc:
            return None, exc
        if profile_err is not None:
            return None, profile_err
        requirements = await maybe_await(self.workspace_conversation_requirements(run.workflow_snapshot, False))
        requirements, req_err = _unwrap_result(requirements)
        if req_err is not None:
            return None, req_err
        credentials = await maybe_await(self.resolve_run_credentials(run))
        ctx = with_privileged_sandbox_setting(ctx, _platform_privileged_lookup(self))
        sandbox, err = await maybe_await(
            self.sandboxes.acquire_run_in(
                ctx,
                run.id,
                workspace_run_id(run),
                profile,
                requirements,
                credentials,
                resources,
            )
        )
        if err is not None:
            return None, err
        from .run_environment import RunEnvironment

        env = RunEnvironment(sandbox=sandbox, credentials=credentials)
        with self.run_env_mu:
            self.run_envs[run.id] = env
        return env, None

    async def _emit_run_event_soon(self, run_id: str, name: str, message: str) -> None:
        fn = getattr(self, "append_run_event", None) or getattr(self, "AppendRunEvent", None)
        if not callable(fn):
            return
        try:
            fn(run_id, name, message)
        except Exception:
            return

    def _schedule_run_event(self, run_id: str, name: str, message: str) -> None:
        fn = getattr(self, "append_run_event", None) or getattr(self, "AppendRunEvent", None)
        if not callable(fn):
            return
        try:
            result = fn(run_id, name, message)
        except Exception:
            return
        if not inspect.isawaitable(result):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            close = getattr(result, "close", None)
            if callable(close):
                close()
            return
        task = loop.create_task(result)
        tasks = getattr(self, "_preparation_event_tasks", None)
        if tasks is None:
            tasks = set()
            self._preparation_event_tasks = tasks
        tasks.add(task)
        task.add_done_callback(tasks.discard)

    async def _flush_preparation_events(self) -> None:
        tasks = getattr(self, "_preparation_event_tasks", None)
        if not tasks:
            return
        pending = [task for task in list(tasks) if not task.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def preparation_sink(self, run_id: str) -> Any:
        def sink(event: Any) -> None:
            name = _event_field(event, "name")
            if name not in _PREPARATION_EVENT_NAMES:
                return
            self._schedule_run_event(run_id, name, _event_field(event, "message"))

        return sink

    PreparationSink = preparation_sink

    def _progress_observer(self, run_id: str) -> Any:
        def observer(event: Any) -> None:
            stage = getattr(event, "stage", "") or ""
            kind = getattr(event, "kind", "") or ""
            message = getattr(event, "message", "") or ""
            self._schedule_run_event(run_id, f"workspace.{stage}.{kind}", message)

        return observer

    def with_preparation_progress(self, ctx: Any, run_id: str) -> Any:
        try:
            from hhcortex import procwatch

            var = getattr(procwatch, "_observer_var", None)
            if var is not None:
                var.set(self._progress_observer(run_id))
        except Exception:
            pass
        return ctx

    WithPreparationProgress = with_preparation_progress

    async def prepare_local_environment(
        self, ctx: Any, run: Any, env: Any
    ) -> tuple[WorkspacePreparationStatus, BaseException | None]:
        from hhcortex import procwatch

        with procwatch.with_observer(self._progress_observer(run.id)):
            ctx = self.with_preparation_progress(ctx, run.id)
            if run_uses_conversation_workspace(run):
                ctx = with_sandbox_git(ctx, env.sandbox, env.credential_snapshot())
            env.preparing = True
            try:
                if int(getattr(env, "active_executions", 0) or 0) == 0:
                    try:
                        await maybe_await(refresh_workspace_git_tools(ctx, env.sandbox))
                    except Exception as exc:
                        return _failed_status(exc), exc
                assets = None
                resolve_assets = getattr(self, "resolve_run_script_mcp_assets", None)
                if callable(resolve_assets):
                    assets = await maybe_await(resolve_assets(run))
                if assets is None:
                    assets = AgentAssetBundle()
                plan = workspace_preparation_plan(run)
                if len(preparation_nodes(plan)) > 0:
                    try:
                        await maybe_await(provision_mcp_assets(ctx, env, env.workspace(), assets, None))
                    except Exception as exc:
                        return _failed_status(exc), exc
                plan = workspace_preparation_plan(run)
                with_ssh = getattr(self, "with_ssh_known_hosts", None)
                ssh_ctx = ctx
                if callable(with_ssh):
                    try:
                        ssh_ctx = await maybe_await(with_ssh(ctx))
                    except Exception:
                        ssh_ctx = ctx
                state, err = await maybe_await(
                    ensure_workspace_preparation(
                        ssh_ctx,
                        env.sandbox,
                        plan,
                        run_repository_contexts(run),
                        self.preparation_sink(run.id),
                    )
                )
                return state, err
            finally:
                env.preparing = False
                await self._flush_preparation_events()

    PrepareLocalEnvironment = prepare_local_environment

    async def _runner_for_request(self, runner_id: str) -> Any:
        runner_fn = getattr(self, "_runner_by_id", None)
        if callable(runner_fn):
            return await maybe_await(runner_fn(runner_id))
        runners = getattr(self.repo, "runners", None)
        fn = getattr(runners, "runner", None)
        if callable(fn):
            return await maybe_await(fn(runner_id))
        return None

    async def prepared_workspace_request(
        self, run: Any, request: RunnerWorkspaceRequest
    ) -> tuple[RunnerWorkspaceRequest, BaseException | None]:
        runner_id = (await maybe_await(self.default_execution_runner(run))) or ""
        runner: Any = None
        if runner_id != "":
            ec = getattr(run, "execution_context", None)
            layout = getattr(ec, "runner_workspace_layout", "") or ""
            if layout != RunnerWorkspaceLayoutShared and len(
                preparation_nodes(workspace_preparation_workflow(run.workflow_snapshot))
            ) > 0:
                return (
                    request,
                    RuntimeError(
                        "此历史运行使用逐节点工作区，不能自动重建共享环境；请重新发起一次运行"
                    ),
                )
            runner = await self._runner_for_request(runner_id)
            if run_is_workspace(run) and (
                runner is None or not runner_supports_conversation_workspace(runner)
            ):
                return (
                    request,
                    RuntimeError(f"对话工作区需要执行机器升级至 {RunnerVersionConversationWorkspace}"),
                )
            if runner is None or not runner_supports_workspace_preparation(runner):
                return (
                    request,
                    RuntimeError(
                        f"执行机器需升级至 {RunnerVersionWorkspacePreparation} 才能准备环境或打开沙箱终端"
                    ),
                )
            if shares_workspace(run) and not runner_supports_workspace_owner_preparation(runner):
                return (
                    request,
                    RuntimeError(
                        f"执行机器需升级至 {RunnerVersionWorkspaceOwnerPreparation} 才能操作共享父工作区中的子 LOOP 环境"
                    ),
                )
        try:
            spec = await maybe_await(self.runner_sandbox_spec(run))
            spec, spec_err = _unwrap_result(spec)
            if spec_err is not None:
                return request, spec_err
        except Exception as exc:
            return request, exc
        request.run_id = run.id
        request.run_kind = getattr(run, "kind", "") or ""
        request.workspace_run_id = workspace_run_id(run)
        request.refresh_clean_repositories = (
            request.operation == RunnerWorkspaceOperationPrepare
            and workspace_can_refresh_repositories(run)
        )
        request.sandbox = spec
        wf = workspace_preparation_plan(run)
        if request.operation == RunnerWorkspaceOperationPreparationRecord:
            wf = workspace_preparation_workflow(run.workflow_snapshot)
            found = False
            for node in getattr(wf, "nodes", None) or []:
                if (
                    getattr(node, "id", "") == request.preparation_node_id
                    and getattr(node, "run_on_workspace_rebuild", False)
                ):
                    found = True
                    break
            if not found:
                return request, RuntimeError("节点未启用工作区重建执行")
        request.workflow = wf
        request.repositories = run_repository_contexts(run)
        credentials = await maybe_await(self.resolve_run_credentials(run))
        invocation = RunnerInvocation()
        from .runner_dispatch import bind_runner_repositories

        bind_runner_repositories(
            invocation,
            run,
            getattr(credentials, "git_user_name", "") or "",
            getattr(credentials, "git_user_email", "") or "",
        )
        invocation.git_ssh_user_id = 0
        invocation.git_http_user_id = 0
        assets = None
        resolve_assets = getattr(self, "resolve_run_script_mcp_assets", None)
        if callable(resolve_assets):
            assets = await maybe_await(resolve_assets(run))
        if assets is None:
            assets = AgentAssetBundle()
        invocation.assets = assets
        invocation.mcp_call_servers = list(getattr(assets, "mcp_servers", None) or [])
        request.preparation_invocation = invocation
        request.terminal_git_ssh_keys = {}
        request.terminal_git_http_credentials = {}
        terminal = getattr(request, "terminal", None)
        terminal_open = (
            request.operation == RunnerWorkspaceOperationTerminal
            and terminal is not None
            and getattr(terminal, "operation", "") == "open"
        )
        if runner_id != "" and (
            request.operation == RunnerWorkspaceOperationPrepare or terminal_open
        ):
            invocation.git_http_credentials = runner_filter_git_http_credentials(
                runner, getattr(credentials, "git_http_credentials", None) or {}
            )
            if len(runner_invocation_git_ssh_remotes(invocation)) > 0:
                invocation.git_ssh_keys = getattr(credentials, "git_ssh_keys", None) or {}
        if runner_id != "" and terminal_open:
            terminal_credentials = await maybe_await(
                self.workspace_terminal_git_credentials(
                    None, run, int(getattr(request, "terminal_owner", 0) or 0)
                )
            )
            terminal_credentials, cred_err = _unwrap_result(terminal_credentials)
            if cred_err is not None:
                return request, cred_err
            if terminal_credentials is None:
                terminal_credentials = TerminalGitCredentials()
            request.terminal_git_http_credentials = runner_filter_git_http_credentials(
                runner, getattr(terminal_credentials, "https", None) or {}
            )
            request.terminal_git_ssh_keys = dict(
                getattr(terminal_credentials, "ssh_keys", None) or {}
            )
        request.run_status = getattr(run, "status", "") or ""
        ec = getattr(run, "execution_context", None)
        request.workspace_layout = getattr(ec, "runner_workspace_layout", "") or ""
        return request, None

    PreparedWorkspaceRequest = prepared_workspace_request

    async def remote_workspace_preparation(
        self, ctx: Any, run: Any, operation: str
    ) -> tuple[WorkspacePreparationStatus, BaseException | None]:
        request, err = await maybe_await(
            self.prepared_workspace_request(
                run, RunnerWorkspaceRequest(run_id=run.id, operation=operation)
            )
        )
        if err is not None:
            return _zero_status(), err
        response, err = await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
        if err is not None:
            return _zero_status(), err
        state = _zero_status()
        payload = getattr(response, "payload", None)
        if payload:
            data: Any = payload
            if isinstance(data, (bytes, bytearray)):
                data = bytes(data).decode("utf-8", errors="replace")
            if isinstance(data, str):
                try:
                    data = json.loads(data) if data.strip() else {}
                except Exception:
                    data = {}
            if isinstance(data, dict):
                state = WorkspacePreparationStatus.from_wire(data)
            elif isinstance(data, WorkspacePreparationStatus):
                state = data
        response_error = getattr(response, "error", "") or ""
        if response_error != "":
            if state.status == "":
                state.status = "failed"
            state.error = response_error
            return state, runner_workspace_response_error(response)
        if state.status == "":
            return state, RuntimeError("执行端尚不支持工作区准备，请更新执行器")
        return state, None

    RemoteWorkspacePreparation = remote_workspace_preparation

    async def workspace_preparation_status(self, ctx: Any, ident: str) -> tuple[WorkspacePreparationStatus, BaseException | None]:
        run = await self.repo.runs.run_state(ident)
        if run is None:
            return _zero_status(), RuntimeError("运行不存在")
        runner_id = await maybe_await(self.default_execution_runner(run))
        if (runner_id or "") != "" or await maybe_await(self.foreign_workspace_bind(run)):
            return await maybe_await(
                self.remote_workspace_preparation(ctx, run, RunnerWorkspaceOperationPreparationStatus)
            )
        root, reason = await maybe_await(self.local_run_workspace(run))
        if (reason or "") != "":
            return _unprepared_status(), None
        with self.run_env_mu:
            scope_env = self.run_envs.get(ident)
        if scope_env is None:
            return _unprepared_status("执行环境尚未检查；文件仍可浏览"), None
        state = read_workspace_preparation_status(root, scope_env.id())
        if state.status == "preparing":
            with self.run_env_mu:
                env = self.run_envs.get(ident)
            active = env is not None and bool(getattr(env, "preparing", False))
            if not active:
                state.status = "unprepared"
                state.error = "上次工作区准备已中断，请重新准备"
        if state.status == "ready":
            with self.run_env_mu:
                env = self.run_envs.get(ident)
            mismatch = ""
            if env is None:
                mismatch = "执行环境尚未检查；文件仍可浏览"
            else:
                epoch, epoch_err = await _read_environment_identity(ctx, env.sandbox)
                if epoch_err is not None or not workspace_preparation_reusable(
                    state,
                    workspace_preparation_plan(run),
                    run_repository_contexts(run),
                    epoch,
                ):
                    mismatch = "执行环境或准备配置已变化，需要重新准备"
            if mismatch != "":
                state.status = "unprepared"
                state.error = mismatch
                for step in state.steps:
                    step.status = "unprepared"
                return state, None
        return state, None

    WorkspacePreparationStatus = workspace_preparation_status

    def _run_busy(self, run: Any) -> bool:
        terminals = getattr(self, "workspace_terminals", None)
        has_scope = getattr(terminals, "has_run_scope", None) if terminals is not None else None
        if callable(has_scope):
            try:
                if has_scope(run.id):
                    return True
            except Exception:
                pass
        return False

    async def _workspace_active_for(self, run: Any) -> bool:
        active = getattr(self, "workspace_active", None)
        if active is None:
            active = getattr(self, "WorkspaceActive", None)
        if callable(active):
            try:
                return bool(await maybe_await(active(run)))
            except Exception:
                return False
        return False

    async def ensure_workspace_ready(
        self, ctx: Any, ident: str
    ) -> tuple[WorkspacePreparationStatus, BaseException | None]:
        run = await self.repo.runs.run_state(ident)
        if run is None:
            return _zero_status(), RuntimeError("运行不存在")
        runner_id = await maybe_await(self.default_execution_runner(run))
        if (runner_id or "") != "" or await maybe_await(self.foreign_workspace_bind(run)):
            return await maybe_await(
                self.remote_workspace_preparation(ctx, run, RunnerWorkspaceOperationPrepare)
            )
        env, err = await maybe_await(self.acquire_conversation_environment(ctx, run))
        if err is not None:
            return _failed_status(err), err
        if env is None:
            failure = RuntimeError("工作区环境不可用")
            return _failed_status(failure), failure
        lock = await _acquire_env_lock(getattr(env, "node_mu", None))
        try:
            current = await self.repo.runs.run_state(ident)
            if current is not None:
                run = current
            busy = (
                run_has_active_node(run)
                or int(getattr(env, "active_executions", 0) or 0) > 0
                or self._run_busy(run)
                or await self._workspace_active_for(run)
            )
            if busy:
                state = read_workspace_preparation_status(env.workspace(), env.id())
                epoch, epoch_err = await _read_environment_identity(ctx, env.sandbox)
                if epoch_err is None and workspace_preparation_reusable(
                    state,
                    workspace_preparation_plan(run),
                    run_repository_contexts(run),
                    epoch,
                ):
                    return state, None
                if state.status != "preparing" and workspace_preparation_trivial(
                    workspace_preparation_plan(run)
                ):
                    return _ready_status(), None
                message = "成员或终端正在使用工作区，请结束当前操作后重新准备"
                return _unprepared_status(message), RuntimeError(message)
            return await maybe_await(self.prepare_local_environment(ctx, run, env))
        finally:
            _release_env_lock(lock)

    EnsureWorkspaceReady = ensure_workspace_ready

    async def prepare_node_workspace(
        self, ctx: Any, run: Any, env: Any
    ) -> tuple[WorkspacePreparationStatus, BaseException | None]:
        if len(
            preparation_nodes(workspace_preparation_workflow(getattr(run, "workflow_snapshot", None)))
        ) == 0:
            return _ready_status(), None
        runner_id = await maybe_await(self.default_execution_runner(run))
        if (runner_id or "") != "":
            if run_is_workspace(run):
                current = await self.repo.runs.run_state(getattr(run, "id", ""))
                if current is not None:
                    run = current

            async def attempt(current_run: Any) -> tuple[WorkspacePreparationStatus, BaseException | None]:
                if run_is_workspace(current_run):
                    state, status_err = await maybe_await(
                        self.remote_workspace_preparation(
                            ctx, current_run, RunnerWorkspaceOperationPreparationStatus
                        )
                    )
                    if status_err is None and state.status == "ready":
                        return state, None
                return await maybe_await(
                    self.remote_workspace_preparation(
                        ctx, current_run, RunnerWorkspaceOperationPrepare
                    )
                )

            wait = getattr(self, "wait_workspace_not_busy", None)
            if callable(wait):
                return await maybe_await(wait(run, attempt, ctx))
            return await attempt(run)
        if (
            run_is_workspace(run)
            and env is not None
            and int(getattr(env, "active_executions", 0) or 0) > 0
        ):
            state = read_workspace_preparation_status(env.workspace(), env.id())
            epoch, epoch_err = await _read_environment_identity(ctx, env.sandbox)
            if epoch_err is None and workspace_preparation_reusable(
                state,
                workspace_preparation_plan(run),
                run_repository_contexts(run),
                epoch,
            ):
                return state, None
            return state, RuntimeError("正在协作的工作区环境发生变化，请等待当前分工结束后重新准备")
        return await maybe_await(self.prepare_local_environment(ctx, run, env))

    PrepareNodeWorkspace = prepare_node_workspace

    async def handle_workspace_terminal(
        self,
        ctx: Any,
        ident: str,
        pool: Any,
        scope: str,
        req: Any,
        actor_id: int = 0,
    ) -> tuple[TerminalResult, BaseException | None]:
        if getattr(req, "operation", "") == "open":
            restore = getattr(self, "restore_conversation_workspace_if_needed", None)
            if callable(restore):
                try:
                    _state, restore_err = _unwrap_result(
                        await maybe_await(restore(ctx, ident))
                    )
                    if restore_err is not None:
                        return TerminalResult(), restore_err
                except Exception as exc:
                    return TerminalResult(), exc
            _state, ready_err = _unwrap_result(
                await maybe_await(self.ensure_workspace_ready(ctx, ident))
            )
            if ready_err is not None:
                return TerminalResult(), ready_err
        run = await self.repo.runs.run_state(ident)
        if run is None:
            run = Run()
        run.id = ident
        credentials = TerminalGitCredentials()
        if getattr(req, "operation", "") == "open":
            credentials = await maybe_await(
                self.workspace_terminal_git_credentials(ctx, run, int(actor_id or 0))
            )
            credentials, cred_err = _unwrap_result(credentials)
            if cred_err is not None:
                return TerminalResult(), cred_err
            if credentials is None:
                credentials = TerminalGitCredentials()
        result, err = _unwrap_result(
            await maybe_await(
                self.handle_prepared_workspace_terminal(
                    ctx, run, pool, scope, req, credentials
                )
            )
        )
        if err is not None:
            return TerminalResult(), err
        return result, None

    HandleWorkspaceTerminal = handle_workspace_terminal

    async def workspace_terminal_git_credentials(
        self, ctx: Any, run: Any, actor_id: int
    ) -> TerminalGitCredentials:
        _ = ctx
        if int(actor_id or 0) <= 0:
            return TerminalGitCredentials()
        https: dict[str, Any] = {}
        keys: dict[str, str] = {}
        try:
            https = await repo_call(self.repo, "git_http_credential_secrets", int(actor_id), domain="users")
        except Exception:
            https = {}
        try:
            keys = await repo_call(
                self.repo,
                "git_ssh_keys_for_remotes",
                int(actor_id),
                ssh_repository_urls(run_repository_contexts(run)),
                domain="users",
            )
        except Exception:
            keys = {}
        return TerminalGitCredentials(https=dict(https or {}), ssh_keys=dict(keys or {}))

    WorkspaceTerminalGitCredentials = workspace_terminal_git_credentials

    async def handle_prepared_workspace_terminal(
        self,
        ctx: Any,
        run: Any,
        pool: Any,
        scope: str,
        req: Any,
        credentials: Any,
    ) -> tuple[TerminalResult, BaseException | None]:
        ident = getattr(run, "id", "") or ""
        if getattr(req, "operation", "") != "open":
            try:
                result = await maybe_await(pool.handle_sandbox(ctx, None, scope, req, None))
                result, err = _unwrap_result(result)
                return (result if result is not None else TerminalResult()), err
            except Exception as exc:
                return TerminalResult(), exc
        with self.run_env_mu:
            env = self.run_envs.get(ident)
        if env is None:
            return TerminalResult(), RuntimeError("工作区环境尚未准备，请重新打开终端")
        lock = None
        locked = False
        if env.driver() == SandboxDriverDocker:
            node_mu = getattr(env, "node_mu", None)
            if not _try_acquire_env_lock(node_mu):
                return TerminalResult(), WorkspaceInUseError()
            lock = node_mu
            locked = True
        try:
            state = read_workspace_preparation_status(env.workspace(), env.id())
            epoch, epoch_err = await _read_environment_identity(ctx, env.sandbox)
            snapshot = getattr(run, "workflow_snapshot", None)
            snap_nodes = getattr(snapshot, "nodes", None) or []
            trivial = len(snap_nodes) > 0 and workspace_preparation_trivial(
                workspace_preparation_plan(run)
            )
            if not trivial and (
                epoch_err is not None or state.status != "ready" or state.environment != epoch
            ):
                return TerminalResult(), RuntimeError("工作区执行环境已变化，请重新准备后打开终端")
            with_ssh = getattr(self, "with_ssh_known_hosts", None)
            ssh_ctx = ctx
            if callable(with_ssh):
                try:
                    ssh_ctx = await maybe_await(with_ssh(ctx))
                except Exception:
                    ssh_ctx = ctx
            result = await maybe_await(
                pool.handle_sandbox_with_git(ssh_ctx, env.sandbox, scope, req, None, credentials)
            )
            result, err = _unwrap_result(result)
            if err is not None:
                return TerminalResult(), err
            return (result if result is not None else TerminalResult()), None
        except Exception as exc:
            return TerminalResult(), exc
        finally:
            if locked:
                _release_env_lock(lock)

    HandlePreparedWorkspaceTerminal = handle_prepared_workspace_terminal

    async def trusted_workspace_request(
        self, ident: str, request: RunnerWorkspaceRequest
    ) -> tuple[RunnerWorkspaceRequest, BaseException | None]:
        run = await self.repo.runs.run_state(ident)
        if run is None:
            return request, RuntimeError("运行不存在")
        return await maybe_await(self.prepared_workspace_request(run, request))

    TrustedWorkspaceRequest = trusted_workspace_request

    async def workspace_remote_host(self, run: Any) -> bool:
        return bool(await maybe_await(self.foreign_workspace_bind(run)))

    WorkspaceRemoteHost = workspace_remote_host

    async def forward_workspace_request(
        self, ctx: Any, run: Any, request: RunnerWorkspaceRequest
    ) -> tuple[Any, BaseException | None]:
        trusted, err = await maybe_await(self.prepared_workspace_request(run, request))
        if err is not None:
            from hhcortex.domain.models import RunnerWorkspaceResponse

            return RunnerWorkspaceResponse(), err
        return await maybe_await(self.request_workspace_checkpoint(ctx, run, trusted))

    ForwardWorkspaceRequest = forward_workspace_request

    async def forward_prepared_workspace_request(
        self, ctx: Any, run: Any, request: RunnerWorkspaceRequest
    ) -> tuple[Any, BaseException | None]:
        ec = getattr(run, "execution_context", None)
        if ec is not None:
            ec.execution_mode = ExecutionModeCloud
        return await maybe_await(self.request_workspace_checkpoint(ctx, run, request))

    ForwardPreparedWorkspaceRequest = forward_prepared_workspace_request

    async def workspace_conversation_requirements(
        self, wf: Any, codex_login_relay: bool
    ) -> Any:
        requirements, _err = await workspace_conversation_requirements(
            self.repo, wf, codex_login_relay
        )
        return requirements

    async def record_node_workspace_preparation(
        self, ctx: Any, run: Any, env: Any, node: Any, output: str
    ) -> BaseException | None:
        text = output or ""
        if len(text) > _OUTPUT_LIMIT:
            raw = text.encode("utf-8")
            if len(raw) > _OUTPUT_LIMIT:
                text = raw[:_OUTPUT_LIMIT].decode("utf-8", errors="ignore")
        if not getattr(node, "run_on_workspace_rebuild", False):
            return None
        runner_id = await maybe_await(self.default_execution_runner(run))
        if (runner_id or "") != "":
            request, err = await maybe_await(
                self.prepared_workspace_request(
                    run,
                    RunnerWorkspaceRequest(
                        run_id=getattr(run, "id", ""),
                        operation=RunnerWorkspaceOperationPreparationRecord,
                        preparation_node_id=getattr(node, "id", ""),
                        preparation_output=text,
                    ),
                )
            )
            if err is not None:
                return err
            response, err = await maybe_await(self.request_workspace_checkpoint(ctx, run, request))
            if err is not None:
                return err
            response_error = getattr(response, "error", "") or ""
            if response_error != "":
                return RuntimeError(f"记录工作区重建步骤失败：{response_error}")
            return None
        lock = await _acquire_env_lock(getattr(env, "node_mu", None) if env is not None else None)
        try:
            _state, err = _unwrap_result(
                await maybe_await(
                    record_workspace_preparation(
                        ctx,
                        getattr(env, "sandbox", env),
                        workspace_preparation_workflow(run.workflow_snapshot),
                        run_repository_contexts(run),
                        getattr(node, "id", ""),
                        text,
                    )
                )
            )
            return err
        finally:
            _release_env_lock(lock)

    RecordNodeWorkspacePreparation = record_node_workspace_preparation

    def workspace_can_refresh_repositories(self, run: Any) -> bool:
        return workspace_can_refresh_repositories(run)


WorkspacePreparationPlan = workspace_preparation_plan
workspaceCanRefreshRepositories = workspace_can_refresh_repositories
workspaceConversationRequirements = workspace_conversation_requirements

__all__ = [
    "WorkspacePreparationMixin",
    "WorkspacePreparationPlan",
    "workspaceCanRefreshRepositories",
    "workspaceConversationRequirements",
    "workspace_can_refresh_repositories",
    "workspace_conversation_requirements",
    "workspace_preparation_plan",
]
