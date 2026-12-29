"""Core engine facade composing all engine mixins.

The behavioral implementation lives in the sibling ``*Mixin`` modules; :class:`Engine` only owns shared state, lifecycle wiring and constructor semantics.

Load order is deterministic (sorted module names) and tolerant of modules that
cannot be imported yet because a sibling lane is still landing them.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib
import logging
import os
import pkgutil
import socket
import threading
from typing import Any

_log = logging.getLogger(__name__)

ERR_EXECUTION_DISABLED = "run execution is disabled on this instance"


class ExecutionDisabledError(Exception):
    """Error raised when execution is disabled."""

    def __init__(self, message: str = ERR_EXECUTION_DISABLED) -> None:
        super().__init__(message)
        self.message = message

    def __str__(self) -> str:
        return self.message


ErrExecutionDisabled = ExecutionDisabledError


def _package_modules() -> list[str]:
    """Return sibling module names in deterministic order."""
    package = importlib.import_module(__package__ or "hhcortex.engine")
    paths = getattr(package, "__path__", None)
    if not paths:
        return []
    names = {info.name for info in pkgutil.iter_modules(list(paths))}
    names.discard("__init__")
    names.discard("engine")
    return sorted(names)


def _compose_mixins() -> list[type]:
    """Import every sibling module and collect its ``*Mixin`` classes."""
    bases: list[type] = []
    seen: set[str] = set()
    for mod_name in _package_modules():
        try:
            module = importlib.import_module(f"{__package__}.{mod_name}")
        except Exception as exc:  # sibling lane may still be landing
            _log.debug("engine mixin module %s unavailable: %s", mod_name, exc)
            continue
        for attr_name, value in list(vars(module).items()):
            if not attr_name.endswith("Mixin"):
                continue
            if not isinstance(value, type) or value is object:
                continue
            if not issubclass(value, object):
                continue
            if value.__name__ in seen:
                continue
            seen.add(value.__name__)
            bases.append(value)
    return bases


class Engine(*_compose_mixins()):
    """Engine facade composing the engine mixins."""

    def __init__(self, store: Any = None, sandboxes: Any = None) -> None:
        host = ""
        try:
            host = socket.gethostname() or ""
        except OSError:
            host = ""
        self._repo = store
        self.sandboxes = sandboxes
        try:
            from hhcortex.runtime.runner import ExecutorRunner

            self.runner = ExecutorRunner()
        except Exception:  # runtime lane may be absent
            self.runner = None

        self.mu = threading.Lock()
        self.state_mu = asyncio.Lock()
        self.running: dict[str, Any] = {}
        self.run_env_mu = threading.Lock()
        self.run_envs: dict[str, Any] = {}
        self.workspace_terminals: Any = None
        self.checkpoint_transfers: Any = None
        self.conversation_saves: dict[str, Any] = {}
        self.workspace_facts: dict[str, Any] = {}

        try:
            from .cloud_pool import CloudRunnerPool

            self.cloud_pool: Any = CloudRunnerPool()
        except Exception:  # sibling lane may be absent
            self.cloud_pool = None
        try:
            from .parallel_exec import KeyedLocks

            self.exec_locks: Any = KeyedLocks()
        except Exception:
            self.exec_locks = None

        self.node_exec_mu = threading.Lock()
        self.node_execs: dict[str, Any] = {}
        self.sub_mu = threading.Lock()
        self.subs: dict[str, set[Any]] = {}
        self.runner_task_mu = threading.Lock()
        self.runner_task_subs: dict[str, set[Any]] = {}
        self.instance_id = f"{host}-{os.getpid()}"
        self.workspace_host = host
        self.lease_ttl = dt.timedelta(seconds=30)
        self.execute_runs = True
        self.draining = False
        self.claim_kick: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)

        self._merge_into_branch: Any = None
        self._find_branch_mr: Any = None
        self._find_branch_mrs_into: Any = None
        self.knowledge: Any = None
        self.runner_dispatch_notify: Any = None
        self.runner_control_notify: Any = None
        self.run_control_notify: Any = None
        self.control_role = ""
        self.control_url = ""
        self.control_token = ""
        self.workspace_control_base = ""
        self.fallback_worker_url = ""
        self.control_client: Any = None
        self.platform_mcp_base = ""
        self.platform_mcp_token = ""
        self.preview: Any = None

        self.obs_mu = threading.Lock()
        self.obs_pending: list[Any] = []
        self.obs_kick: asyncio.Queue[Any] = asyncio.Queue(maxsize=1)

        self._workspace_active: Any = None
        self._workspace_checkpoint_transport: Any = None
        self._select_sop_sandbox: Any = None
        self._generate_sop_work_branch: Any = None
        self._resolve_git_commit_identity: Any = None
        self._maintenance_started = False

    # --- Field aliases ---

    @property
    def repo(self) -> Any:
        return self._repo

    @repo.setter
    def repo(self, value: Any) -> None:
        self._repo = value

    @property
    def store(self) -> Any:
        return self._repo

    @store.setter
    def store(self, value: Any) -> None:
        self._repo = value

    @property
    def merge_into_branch(self) -> Any:
        return self._merge_into_branch

    @merge_into_branch.setter
    def merge_into_branch(self, value: Any) -> None:
        self._merge_into_branch = value

    @property
    def MergeIntoBranch(self) -> Any:
        return self._merge_into_branch

    @MergeIntoBranch.setter
    def MergeIntoBranch(self, value: Any) -> None:
        self._merge_into_branch = value

    @property
    def find_branch_mr(self) -> Any:
        return self._find_branch_mr

    @find_branch_mr.setter
    def find_branch_mr(self, value: Any) -> None:
        self._find_branch_mr = value

    @property
    def FindBranchMR(self) -> Any:
        return self._find_branch_mr

    @FindBranchMR.setter
    def FindBranchMR(self, value: Any) -> None:
        self._find_branch_mr = value

    @property
    def find_branch_mrs_into(self) -> Any:
        return self._find_branch_mrs_into

    @find_branch_mrs_into.setter
    def find_branch_mrs_into(self, value: Any) -> None:
        self._find_branch_mrs_into = value

    @property
    def FindBranchMRsInto(self) -> Any:
        return self._find_branch_mrs_into

    @FindBranchMRsInto.setter
    def FindBranchMRsInto(self, value: Any) -> None:
        self._find_branch_mrs_into = value

    @property
    def workspace_active(self) -> Any:
        return self._workspace_active

    @workspace_active.setter
    def workspace_active(self, value: Any) -> None:
        self._workspace_active = value

    @property
    def WorkspaceActive(self) -> Any:
        return self._workspace_active

    @WorkspaceActive.setter
    def WorkspaceActive(self, value: Any) -> None:
        self._workspace_active = value

    @property
    def workspace_checkpoint_transport(self) -> Any:
        return self._workspace_checkpoint_transport

    @workspace_checkpoint_transport.setter
    def workspace_checkpoint_transport(self, value: Any) -> None:
        self._workspace_checkpoint_transport = value

    @property
    def WorkspaceCheckpointTransport(self) -> Any:
        return self._workspace_checkpoint_transport

    @WorkspaceCheckpointTransport.setter
    def WorkspaceCheckpointTransport(self, value: Any) -> None:
        self._workspace_checkpoint_transport = value

    @property
    def select_sop_sandbox(self) -> Any:
        return self._select_sop_sandbox

    @select_sop_sandbox.setter
    def select_sop_sandbox(self, value: Any) -> None:
        self._select_sop_sandbox = value

    @property
    def SelectSOPSandbox(self) -> Any:
        return self._select_sop_sandbox

    @SelectSOPSandbox.setter
    def SelectSOPSandbox(self, value: Any) -> None:
        self._select_sop_sandbox = value

    @property
    def generate_sop_work_branch(self) -> Any:
        return self._generate_sop_work_branch

    @generate_sop_work_branch.setter
    def generate_sop_work_branch(self, value: Any) -> None:
        self._generate_sop_work_branch = value

    @property
    def GenerateSOPWorkBranch(self) -> Any:
        return self._generate_sop_work_branch

    @GenerateSOPWorkBranch.setter
    def GenerateSOPWorkBranch(self, value: Any) -> None:
        self._generate_sop_work_branch = value

    @property
    def resolve_git_commit_identity(self) -> Any:
        return self._resolve_git_commit_identity

    @resolve_git_commit_identity.setter
    def resolve_git_commit_identity(self, value: Any) -> None:
        self._resolve_git_commit_identity = value

    @property
    def ResolveGitCommitIdentity(self) -> Any:
        return self._resolve_git_commit_identity

    @ResolveGitCommitIdentity.setter
    def ResolveGitCommitIdentity(self, value: Any) -> None:
        self._resolve_git_commit_identity = value

    # --- Engine methods ---

    def configure_knowledge(self, exec: Any) -> None:
        if self is None:
            return
        with self.mu:
            self.knowledge = exec

    ConfigureKnowledge = configure_knowledge

    def knowledge_executor(self) -> Any:
        if self is None:
            return None
        with self.mu:
            exec = self.knowledge
        if exec is not None:
            return exec
        if self.repo is None:
            return None
        try:
            from hhcortex.knowledge.executor import Executor
            from hhcortex.knowledge.service import Service

            exec = Executor(Service(self.repo))
        except Exception as exc:  # knowledge lane may be absent
            _log.debug("knowledge executor unavailable: %s", exc)
            return None
        with self.mu:
            if self.knowledge is None:
                self.knowledge = exec
            exec = self.knowledge
        return exec

    knowledgeExecutor = knowledge_executor

    async def start_maintenance(self, ctx: Any = None) -> None:
        with self.mu:
            if self._maintenance_started:
                return
            self._maintenance_started = True
        loop = asyncio.get_running_loop()
        for method_name in ("reclaim_sandboxes", "sandbox_sweep", "observation_flush_loop"):
            fn = getattr(self, method_name, None)
            if not callable(fn):
                continue
            try:
                if method_name == "observation_flush_loop":
                    coro = fn(ctx)
                else:
                    coro = fn(ctx)
                loop.create_task(coro)
            except Exception as exc:  # background loop failure logged only
                _log.debug("engine maintenance %s failed to start: %s", method_name, exc)

    StartMaintenance = start_maintenance

    def configure_execution(
        self,
        instance_id: str,
        workspace_host: str,
        ttl: Any,
        enabled: bool,
    ) -> None:
        with self.mu:
            trimmed_id = (instance_id or "").strip()
            if trimmed_id != "":
                self.instance_id = trimmed_id
            trimmed_host = (workspace_host or "").strip()
            if trimmed_host != "":
                self.workspace_host = trimmed_host
            if isinstance(ttl, dt.timedelta):
                if ttl > dt.timedelta(0):
                    self.lease_ttl = ttl
            elif ttl is not None:
                try:
                    seconds = float(ttl)
                except (TypeError, ValueError):
                    seconds = 0.0
                if seconds > 0:
                    self.lease_ttl = dt.timedelta(seconds=seconds)
            self.execute_runs = bool(enabled)

    ConfigureExecution = configure_execution

    def configure_platform_mcp(self, base_url: str, token: str = "") -> None:
        with self.mu:
            self.platform_mcp_base = (base_url or "").strip().rstrip("/")
            self.platform_mcp_token = (token or "").strip()

    ConfigurePlatformMCP = configure_platform_mcp

    def set_preview(self, svc: Any) -> None:
        self.preview = svc
        if svc is not None:
            setter = getattr(svc, "set_host", None) or getattr(svc, "SetHost", None)
            if callable(setter):
                setter(self)

    SetPreview = set_preview

    def Preview(self) -> Any:
        return self.preview

    async def on_runner_task_completed(self, task: Any) -> None:
        if self.preview is None:
            return
        handler = getattr(self.preview, "on_archive_task_completed", None) or getattr(
            self.preview, "OnArchiveTaskCompleted", None
        )
        if callable(handler):
            result = handler(task)
            if hasattr(result, "__await__"):
                await result

    OnRunnerTaskCompleted = on_runner_task_completed


def new_engine(store: Any = None, sandboxes: Any = None) -> Engine:
    return Engine(store, sandboxes)


def new(store: Any = None, sandboxes: Any = None) -> Engine:
    return Engine(store, sandboxes)


New = new_engine
create_engine = new_engine
createEngine = new_engine


__all__ = [
    "ERR_EXECUTION_DISABLED",
    "Engine",
    "ErrExecutionDisabled",
    "ExecutionDisabledError",
    "New",
    "createEngine",
    "create_engine",
    "new",
    "new_engine",
]