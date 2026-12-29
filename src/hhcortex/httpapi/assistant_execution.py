"""Assistant execution target validation and session mode handler."""

from __future__ import annotations

from typing import Any

from . import gin_helpers as gh
from .assistant_preferences import current_user, handler_repo, repo_call

EXECUTION_MODE_CLOUD = "cloud"
EXECUTION_MODE_RUNNER = "runner"
RUNNER_VERSION_CONVERSATION_CLI = "0.10.1"
ERR_ASSISTANT_EXECUTION_LOCKED = "会话已绑定执行机器，不能更改"
ERR_ASSISTANT_RUNNER_ACCESS_REVOKED = "当前无法使用会话绑定的执行机器，请新建对话或联系机器绑定人恢复共享"


def _get(obj: Any, name: str, camel: str | None = None, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        if camel and camel in obj:
            return obj[camel]
        return default
    return getattr(obj, name, default)


def _target(pool: str, runner_id: str) -> Any:
    from hhcortex.domain.models import AssistantExecutionTarget

    return AssistantExecutionTarget(pool=pool, runner_id=runner_id)


def _target_equal(left: Any, right: Any) -> bool:
    return str(_get(left, "pool", default="")) == str(_get(right, "pool", default="")) and str(
        _get(left, "runner_id", "runnerID", "") or ""
    ) == str(_get(right, "runner_id", "runnerID", "") or "")


def _session_execution(session: Any) -> Any:
    target = _get(session, "execution_target", "executionTarget", None)
    if target is not None:
        return target
    return _target(EXECUTION_MODE_CLOUD, "")


def draft_execution_target(old: Any, requested: Any) -> Any:
    if requested is None:
        requested = _get(old, "execution_target", "executionTarget", None)
    old_id = str(_get(old, "id", default="") or "")
    if requested is not None and old_id and _target_equal(requested, _session_execution(old)) and str(_get(requested, "pool", default="")) == EXECUTION_MODE_CLOUD:
        return _target(EXECUTION_MODE_CLOUD, "")
    return requested


async def _runner_call(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    repo = handler_repo(handler)
    if repo is None:
        return default
    for target in (getattr(repo, "runners", None), repo):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                return await gh.await_maybe(fn(*args))
    return default


def _runner_supports_conversation_cli(runner: Any) -> bool:
    fn = getattr(runner, "supports_conversation_cli", None)
    if callable(fn):
        return bool(fn())
    version = str(_get(runner, "runner_version", "runnerVersion", "") or "")
    if not version:
        return False
    try:
        from hhcortex.runtime.runner import version_at_least

        return bool(version_at_least(version, RUNNER_VERSION_CONVERSATION_CLI))
    except Exception:
        return version >= RUNNER_VERSION_CONVERSATION_CLI


async def _repo_runner_access(
    handler: Any,
    runner: Any,
    project_id: str,
    user_id: int,
    names: tuple[str, ...],
) -> bool | None:
    repo = handler_repo(handler)
    for target in (getattr(repo, "runners", None), repo):
        if target is None:
            continue
        for name in names:
            fn = getattr(target, name, None)
            if callable(fn):
                return bool(await gh.await_maybe(fn(runner, project_id, user_id)))
    return None


def _runner_supports_cli_settings(runner: Any) -> bool:
    try:
        from hhcortex.domain.runner import runner_supports_cli_settings

        return bool(runner_supports_cli_settings(runner))
    except Exception:
        version = str(_get(runner, "runner_version", "runnerVersion", "") or "")
        try:
            from hhcortex.domain.runner import version_at_least

            return bool(version_at_least(version, "0.10.2"))
        except Exception:
            return version >= "0.10.2"


async def can_use_conversation_runner(handler: Any, runner: Any, project_id: str, user_id: int) -> bool:
    for name in ("can_use_conversation_runner", "CanUseConversationRunner"):
        fn = getattr(handler, name, None)
        if callable(fn):
            try:
                return bool(await gh.await_maybe(fn(runner, project_id, user_id)))
            except TypeError:
                try:
                    return bool(await gh.await_maybe(fn(project_id, user_id)))
                except Exception:
                    pass
    repo_result = await _repo_runner_access(
        handler,
        runner,
        project_id,
        user_id,
        ("can_use_conversation_runner", "CanUseConversationRunner"),
    )
    if repo_result is not None:
        return repo_result
    owner = int(_get(runner, "owner_user_id", "ownerUserID", 0) or 0)
    if owner == 0:
        return True
    if owner == user_id:
        return True
    shared = _get(runner, "shared_project_ids", "sharedProjectIDs", []) or []
    return project_id in shared


async def can_use_runner(handler: Any, runner: Any, project_id: str, user_id: int) -> bool:
    for name in ("can_use_runner", "CanUseRunner"):
        fn = getattr(handler, name, None)
        if callable(fn):
            try:
                return bool(await gh.await_maybe(fn(runner, project_id, user_id)))
            except TypeError:
                try:
                    return bool(await gh.await_maybe(fn(project_id, user_id)))
                except Exception:
                    pass
    repo_result = await _repo_runner_access(
        handler, runner, project_id, user_id, ("can_use_runner", "CanUseRunner")
    )
    if repo_result is not None:
        return repo_result
    owner = int(_get(runner, "owner_user_id", "ownerUserID", 0) or 0)
    if owner == 0 or owner == user_id:
        return True
    shared = _get(runner, "shared_project_ids", "sharedProjectIDs", []) or []
    return project_id in shared


def runner_uses_local_login(runner: Any, engine: str) -> bool:
    try:
        from .assistant_engine_cli import assistant_supports_runner_login

        supports = assistant_supports_runner_login(engine)
    except Exception:
        supports = engine in ("claude", "claude-code", "codex", "cursor", "kimi")
    if not supports:
        return False
    fn = getattr(runner, "runtime_auth_mode", None)
    if callable(fn):
        return str(fn(engine) or "") == "local"
    runtimes = _get(runner, "runtimes", default={}) or {}
    if isinstance(runtimes, dict):
        item = runtimes.get(engine)
        if isinstance(item, dict):
            return str(item.get("auth_mode", item.get("authMode", "")) or "") == "local"
        return str(getattr(item, "auth_mode", "") or "") == "local"
    return False


class AssistantExecutionMixin:
    async def conversation_runner(self, ctx: Any, session: Any, check_access: bool = True) -> Any:
        if getattr(self, "runner_controls", None) is None:
            raise RuntimeError("conversation execution machine unavailable")
        runner_id = str(_get(session, "execution_runner_id", "ExecutionRunnerID", "") or "")
        runner = await _runner_call(self, ("runner", "Runner"), runner_id, default=None)
        if runner is None:
            raise RuntimeError("conversation execution machine unavailable")
        if check_access:
            require_share = bool(
                _get(session, "require_runner_share", "requireRunnerShare", False)
            )
            try:
                from .assistant_session_origin import assistant_session_origin_from

                origin = assistant_session_origin_from(ctx)
                if origin.source == "scheduled":
                    require_share = True
            except Exception:
                pass
            project_id = str(_get(session, "project_id", "ProjectID", "") or "")
            user_id = int(_get(session, "user_id", "UserID", 0) or 0)
            if not await self.can_use_bound_runner(
                runner, project_id, user_id, require_share
            ):
                raise RuntimeError(ERR_ASSISTANT_RUNNER_ACCESS_REVOKED)
        if str(_get(runner, "status", default="") or "") != "online":
            raise RuntimeError("conversation execution machine unavailable")
        if not _runner_supports_conversation_cli(runner):
            raise RuntimeError(f"执行机器需升级至 {RUNNER_VERSION_CONVERSATION_CLI}")
        if (
            bool(_get(session, "runner_login", "RunnerLogin", False))
            or bool(_get(session, "transient", "Transient", False))
        ) and not _runner_supports_cli_settings(runner):
            raise RuntimeError(
                "执行机器需升级至 0.10.2 才能使用对话本机登录和 CLI 测试"
            )
        return runner

    async def new_execution_target(self, user_id: int, project_id: str, requested: Any) -> Any:
        target = _target(EXECUTION_MODE_CLOUD, "")
        if requested is not None:
            target = requested
        pool = str(_get(target, "pool", default="") or "")
        runner_id = str(_get(target, "runner_id", "runnerID", "") or "")
        if pool == EXECUTION_MODE_CLOUD:
            if runner_id:
                raise ValueError("云端机器由平台分配")
            engine = getattr(self, "engine", None)
            if engine is not None:
                fn = getattr(engine, "conversation_cloud_runner", None) or getattr(engine, "ConversationCloudRunner", None)
                if callable(fn):
                    runner_id = str(await gh.await_maybe(fn(project_id)) or "")
            return _target(EXECUTION_MODE_CLOUD, runner_id)
        if pool == EXECUTION_MODE_RUNNER:
            runner = await _runner_call(self, ("runner", "Runner"), runner_id, default=None)
            if runner is None or not await can_use_conversation_runner(self, runner, project_id, user_id):
                raise ValueError("无权使用此执行机器")
            if not _runner_supports_conversation_cli(runner):
                raise ValueError(f"执行机器需升级至 {RUNNER_VERSION_CONVERSATION_CLI} 才能执行对话")
            return target
        raise ValueError("无效的执行机器")

    async def can_use_bound_runner(self, runner: Any, project_id: str, user_id: int, require_share: bool) -> bool:
        owner = int(_get(runner, "owner_user_id", "ownerUserID", 0) or 0)
        if owner == 0:
            return True
        if require_share:
            return await can_use_runner(self, runner, project_id, user_id)
        return await can_use_conversation_runner(self, runner, project_id, user_id)

    async def can_use_bound_execution_target(self, target: Any, project_id: str, user_id: int, require_share: bool) -> bool:
        if str(_get(target, "pool", default="")) != EXECUTION_MODE_RUNNER:
            return True
        runner_id = str(_get(target, "runner_id", "runnerID", "") or "")
        runner = await _runner_call(self, ("runner", "Runner"), runner_id, default=None)
        if runner is None:
            return False
        return await self.can_use_bound_runner(runner, project_id, user_id, require_share)

    async def bind_turn_execution_target(self, request: Any, req: Any, user_id: int, saved: Any) -> Any:
        locked = bool(_get(saved, "execution_target_locked", "executionTargetLocked", False))
        if not locked:
            try:
                from hhcortex.domain.assistant import assistant_session_execution_locked

                locked = bool(assistant_session_execution_locked(saved))
            except Exception:
                locked = bool(_get(saved, "messages", default=[]) or []) or bool(_get(saved, "run_id", "runID", ""))
        saved_id = str(_get(saved, "id", default="") or "")
        requested = _get(req, "execution_target", "executionTarget", None)
        if saved_id and locked:
            target = _session_execution(saved)
            if requested is not None and not _target_equal(requested, target):
                raise ValueError(ERR_ASSISTANT_EXECUTION_LOCKED)
            require_share = False
            try:
                from .assistant_session_origin import assistant_session_origin_from

                origin = assistant_session_origin_from(getattr(request, "state", None))
                require_share = origin.source == "scheduled"
            except Exception:
                require_share = False
            if not await self.can_use_bound_execution_target(target, str(_get(saved, "project_id", "projectID", "") or ""), user_id, require_share):
                raise PermissionError(ERR_ASSISTANT_RUNNER_ACCESS_REVOKED)
            return target
        try:
            return await self.new_execution_target(user_id, str(_get(req, "project_id", "projectID", "") or ""), draft_execution_target(saved, requested))
        except ValueError as exc:
            raise ValueError(str(exc)) from None

    async def assistant_login_runner(self, user_id: int, target: Any, engine: str) -> Any:
        if target is None or str(_get(target, "pool", default="")) != EXECUTION_MODE_RUNNER:
            from hhcortex.domain.models import Runner

            return Runner()
        runner_id = str(_get(target, "runner_id", "runnerID", "") or "")
        runner = await _runner_call(self, ("runner", "Runner"), runner_id, default=None)
        if runner is not None and int(_get(runner, "owner_user_id", "ownerUserID", 0) or 0) == user_id and runner_uses_local_login(runner, engine):
            return runner
        from hhcortex.domain.models import Runner

        return Runner()

    async def assistant_uses_runner_login(self, user_id: int, target: Any, engine: str) -> bool:
        runner = await self.assistant_login_runner(user_id, target, engine)
        return bool(_get(runner, "id", default="") or "")

    async def session_mode(self, request: Any) -> Any:
        user = await current_user(self, request)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        params = getattr(getattr(request, "state", None), "path_params", {}) or {}
        session_id = params.get("id", "")
        owner, _shared, err = await self.conversation_scope(request, session_id, "", "", user.id)
        if err is not None:
            return gh.json_response({"error": str(err)}, 403)
        saved = await repo_call(self, ("assistant_session", "AssistantSession"), owner, session_id, default=None)
        if saved is None:
            return gh.json_response({"error": "会话不存在"}, 404)
        gen, ok = await self.read_generation(owner, _get(saved, "id", default="") or "")
        if ok and gen is not None and _get(gen, "status", default="") == "running":
            return gh.json_response({"error": "请先停止当前生成再切换模式"}, 409)
        body = await gh.decode(request) or {}
        mode = str(body.get("mode", "") or "") if isinstance(body, dict) else ""
        if mode == "workspace":
            run_id = str(_get(saved, "workspace_run_id", "workspaceRunID", "") or "")
            if _get(saved, "run_id", "runID", ""):
                run_id = _get(saved, "run_id", "runID", "")
            run = await self._run_state(run_id)
            if run is None:
                return gh.json_response({"error": "工作区与会话不在同一执行机器"}, 409)
            execution = _get(run, "execution_context", "executionContext", None)
            exec_runner = str(_get(execution, "execution_runner_id", "executionRunnerID", "") or "") if execution is not None else ""
            if exec_runner != str(_get(_session_execution(saved), "runner_id", "runnerID", "") or ""):
                return gh.json_response({"error": "工作区与会话不在同一执行机器"}, 409)
            if self._run_is_personal_workspace(run):
                try:
                    from .assistant_workspace_open import conversation_may_bind

                    may_bind = conversation_may_bind(saved, run, _get(saved, "project_id", "projectID", "") or "")
                except Exception:
                    may_bind = False
                if int(getattr(user, "id", 0)) != int(_get(saved, "user_id", "userID", 0) or 0) or not may_bind:
                    return gh.json_response({"error": "无权访问个人工作区"}, 403)
            if not self._run_is_workspace(run) and not self._sop_stopped(run):
                return gh.json_response({"error": "请先暂停或接管 LOOP，再进入工作区模式"}, 409)
            if getattr(self, "engine", None) is None:
                return gh.json_response({"error": "工作区引擎不可用"}, 409)
            engine = self.engine
            fn = getattr(engine, "trusted_workspace_request", None) or getattr(engine, "TrustedWorkspaceRequest", None)
            request_obj = None
            if callable(fn):
                try:
                    request_obj = await gh.await_maybe(fn(run_id, {}))
                except Exception:
                    request_obj = None
            sandbox = _get(request_obj, "sandbox", default=None) if request_obj is not None else None
            if sandbox is None:
                return gh.json_response({"error": "对话工作区只支持 Docker 或 native 沙箱"}, 409)
            profile = _get(sandbox, "profile", default=None)
            driver = str(_get(profile, "driver", default="") or "") if profile is not None else ""
            if driver not in ("docker", "native"):
                return gh.json_response({"error": "对话工作区只支持 Docker 或 native 沙箱"}, 409)
        try:
            await repo_call(self, ("set_assistant_runtime_mode", "SetAssistantRuntimeMode"), owner, _get(saved, "id", default=""), _get(saved, "project_id", "projectID", "") or "", mode)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 409)
        saved = await repo_call(self, ("assistant_session", "AssistantSession"), owner, _get(saved, "id", default=""), default=saved)
        return gh.json_response(self.sanitize_assistant_session_for_viewer(saved, user.id))

    async def _run_state(self, run_id: str) -> Any:
        repo = handler_repo(self)
        if repo is None:
            return None
        runs = getattr(repo, "runs", None)
        for target in (runs, repo):
            if target is None:
                continue
            fn = getattr(target, "run_state", None) or getattr(target, "RunState", None)
            if callable(fn):
                return await gh.await_maybe(fn(run_id))
        return None

    @staticmethod
    def _run_is_workspace(run: Any) -> bool:
        return str(_get(run, "kind", default="") or "") == "workspace"

    @staticmethod
    def _run_is_personal_workspace(run: Any) -> bool:
        execution = _get(run, "execution_context", "executionContext", None)
        return bool(_get(run, "kind", default="") == "workspace" and _get(execution, "personal_workspace", "personalWorkspace", False) if execution is not None else False)

    @staticmethod
    def _sop_stopped(run: Any) -> bool:
        status = str(_get(run, "status", default="") or "")
        return status in ("paused", "cancelled", "failed", "succeeded", "waiting")


def _route_proxy(server: Any, method: str) -> Any:
    async def endpoint(request: Any) -> Any:
        handler = server.handlers.get("assistant")
        if handler is None:
            from .assistant import AssistantHandlers

            handler = AssistantHandlers(server)
            server.handlers["assistant"] = handler
            server.assistant = handler
        return await getattr(handler, method)(request)

    return endpoint


def register_routes(server: Any) -> None:
    server.add_route("PUT", "/api/assistant/sessions/:id/mode", _route_proxy(server, "session_mode"))


__all__ = [
    "ERR_ASSISTANT_EXECUTION_LOCKED",
    "ERR_ASSISTANT_RUNNER_ACCESS_REVOKED",
    "AssistantExecutionMixin",
    "can_use_conversation_runner",
    "can_use_runner",
    "draft_execution_target",
    "register_routes",
    "runner_uses_local_login",
]