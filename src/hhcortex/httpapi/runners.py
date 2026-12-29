"""Runner management plane and machine plane endpoints.

Sub-capability endpoints live in the
sibling ``runner_*.py`` mixins; this module wires them into one handler group
and implements registration, heartbeat, task claiming and preview uploads.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import copy
import datetime as dt
import hashlib
import hmac
import os
import re
import secrets
import threading
import unicodedata
from dataclasses import dataclass
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from . import auth_context as ac
from . import gin_helpers as gh
from .runner_artifacts import RunnerArtifactsMixin
from .runner_maintenance import RunnerMaintenanceMixin
from .runner_models import RunnerModelsMixin, runner_view_for_user
from .runner_preview import RunnerPreviewConnectMixin
from .runner_privileged_sandbox import RunnerPrivilegedSandboxMixin
from .runner_project_credentials import RunnerProjectCredentialsMixin
from .runner_runtime_check import RunnerRuntimeCheckMixin
from .runner_workspace_root import RunnerWorkspaceRootMixin
from .runner_ws import (
    RUNNER_WORKSPACE_RELAY_PATH,
    RunnerControlConnectMixin,
    RunnerControlHub,
    RunnerControlMessage,
    handle_runner_workspace_relay,
    relay_runner_workspace_to_successor,
)
from .runs_helpers import (
    path_param,
    runner_supports,
    sorted_map,
    subrepo,
    wire_obj,
    wire_time,
)
from .server import HandlerBase

runnerLongPollDefault = 30.0
runnerDBPollDefault = 1.0
runnerOfflineThreshold = 90.0
runnerTaskLeaseTTL = 120.0
runnerSweepInterval = 15.0
runnerSessionTokenPrefix = "afr_"
runnerSessionTTL = 30 * 24 * 3600.0
runnerBindCodeTTL = 10.0 * 60.0
runnerBindCodePrefix = "bind-"
runnerHeartbeatIntervalNS = 30_000_000_000
runnerLeaseTTLNS = 120_000_000_000

_DURATION_PART = re.compile(r"(\d+(?:\.\d+)?)(ns|us|µs|μs|ms|s|m|h)")
_DURATION_UNITS = {
    "ns": 1e-9,
    "us": 1e-6,
    "µs": 1e-6,
    "μs": 1e-6,
    "ms": 1e-3,
    "s": 1.0,
    "m": 60.0,
    "h": 3600.0,
}


def _utc_now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _parse_go_duration(raw: str) -> float | None:
    """Parse a duration string into seconds; return None on error."""
    text = (raw or "").strip()
    if text == "":
        return None
    sign = 1.0
    if text[0] in "+-":
        if text[0] == "-":
            sign = -1.0
        text = text[1:]
    if text == "0":
        return 0.0
    if text == "":
        return None
    pos = 0
    total = 0.0
    while pos < len(text):
        match = _DURATION_PART.match(text, pos)
        if match is None:
            return None
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        pos = match.end()
    return sign * total


def runnerLongPollTimeout() -> float:
    raw = os.environ.get("AGENTFLOW_RUNNER_LONG_POLL_TIMEOUT", "").strip()
    if raw != "":
        parsed = _parse_go_duration(raw)
        if parsed is not None and parsed > 0 and parsed <= 300.0:
            return parsed
    return runnerLongPollDefault


def runnerDBPollInterval() -> float:
    raw = os.environ.get("AGENTFLOW_RUNNER_DB_POLL_INTERVAL", "").strip()
    if raw != "":
        parsed = _parse_go_duration(raw)
        if parsed is not None and parsed > 0 and parsed <= 30.0:
            return parsed
    return runnerDBPollDefault


def runnerBootstrapToken() -> str:
    return os.environ.get("AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN", "").strip()


def constantTimeEqual(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def random_id() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(12)).decode("ascii").rstrip("=")


def new_runner_session_token() -> tuple[str, str]:
    plain = runnerSessionTokenPrefix + base64.urlsafe_b64encode(
        secrets.token_bytes(32)
    ).decode("ascii").rstrip("=")
    digest = hashlib.sha256(plain.encode("utf-8")).hexdigest()
    return plain, digest


# ---------------------------------------------------------------------------
# Long-poll waiter registry
# ---------------------------------------------------------------------------


class runnerWaiter:
    def __init__(self, ident: int, providers: list[str], loop: asyncio.AbstractEventLoop) -> None:
        self.id = ident
        self.providers = list(providers)
        self.event = asyncio.Event()
        self._loop = loop

    def wake(self) -> None:
        try:
            self._loop.call_soon_threadsafe(self.event.set)
        except RuntimeError:
            self.event.set()

    def accepts(self, providers: list[str]) -> bool:
        wanted = [str(item).casefold() for item in providers]
        return any(str(have).casefold() in wanted for have in self.providers)


class runnerWaiterRegistry:
    def __init__(self) -> None:
        self.mu = threading.Lock()
        self.next_id = 0
        self.waiters: dict[int, runnerWaiter] = {}

    def register(self, providers: list[str]) -> runnerWaiter:
        with self.mu:
            self.next_id += 1
            loop = asyncio.get_running_loop()
            waiter = runnerWaiter(self.next_id, list(providers), loop)
            self.waiters[waiter.id] = waiter
            return waiter

    def unregister(self, waiter: runnerWaiter) -> None:
        with self.mu:
            self.waiters.pop(waiter.id, None)

    def notify(self, providers: list[str]) -> None:
        with self.mu:
            waiters = list(self.waiters.values())
        for waiter in waiters:
            if waiter.accepts(providers):
                waiter.wake()


@dataclass
class runnerBindCode:
    userID: int
    expiresAt: dt.datetime


# ---------------------------------------------------------------------------
# Helpers shared with sibling mixins
# ---------------------------------------------------------------------------


def _runner_model() -> Any:
    from hhcortex.domain import models

    return models


def _runner_domain() -> Any:
    from hhcortex.domain import runner as runner_mod

    return runner_mod


def _field(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    return {}


def _parse_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool) or value is None:
        return default
    if isinstance(value, int):
        return value
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _is_zero_time(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, dt.datetime):
        return value.year <= 1
    return False


def _truncate_prompt(prompt: str) -> str:
    raw = prompt.encode("utf-8")
    if len(raw) <= 512:
        return prompt
    return raw[:512].decode("utf-8", errors="replace") + "..."


def _runner_public(runner: Any) -> Any:
    fn = getattr(_runner_domain(), "public_runner", None)
    if callable(fn):
        return fn(runner)
    return copy.copy(runner)


def _runner_public_task(task: Any) -> Any:
    fn = getattr(_runner_domain(), "public_runner_task", None)
    if callable(fn):
        return fn(task)
    return copy.copy(task)


def _wire_task(task: Any) -> dict[str, Any]:
    to_wire = getattr(task, "to_wire", None)
    if callable(to_wire):
        return to_wire()
    return wire_obj(task)


def validateRunnerTaskOutputs(outputs: Any) -> str:
    if outputs is None:
        return ""
    from hhcortex.domain import constants
    from hhcortex.domain.runner import safe_workspace_rel_path

    recovery_state = str(getattr(outputs, "recovery_state", "") or "")
    valid_states = {
        "",
        constants.RunRecoveryNone,
        constants.RunRecoveryMissingResult,
        constants.RunRecoveryRepositoryMismatch,
        constants.RunRecoveryRetryDecision,
    }
    if recovery_state not in valid_states:
        return "未知的节点恢复状态"
    files = getattr(outputs, "files", None) or {}
    if len(files) > 64:
        return "单次最多上报 64 个产物文件"
    patches = getattr(outputs, "patches", None) or {}
    if len(patches) > 64:
        return "单次最多上报 64 个仓库的变更清单"
    for path, content in files.items():
        if not safe_workspace_rel_path(str(path)):
            return f"产物路径 {gh.go_quote(str(path))} 不合法"
        if len(str(content).encode("utf-8")) > constants.MaxInlineRunnerArtifactBytes:
            return f"旧版行内产物 {path} 超过 1 MiB 上传限制"
    for path, message in (getattr(outputs, "file_errors", None) or {}).items():
        if not safe_workspace_rel_path(str(path)) or len(str(message).encode("utf-8")) > 2048:
            return "无效的产物错误报告"
    for paths in (
        getattr(outputs, "too_large", None) or [],
        getattr(outputs, "fresh_output_files", None) or [],
    ):
        for path in paths:
            if not safe_workspace_rel_path(str(path)):
                return f"产物路径 {gh.go_quote(str(path))} 不合法"
    for directory, patch in patches.items():
        key = str(directory)
        if key != "" and not safe_workspace_rel_path(key):
            return f"仓库目录 {gh.go_quote(key)} 不合法"
        if len(str(patch).encode("utf-8")) > 1 << 20:
            return f"仓库 {key} 的变更清单超过 1MB"
    recovered = getattr(outputs, "recovered", None) or []
    if len(recovered) > 64:
        return "单次最多上报 64 条收回记录"
    return ""


def resolveRunnerTaskSandbox(task: Any, runner_os: str) -> Any:
    sandbox = getattr(task, "sandbox", None)
    if sandbox is None:
        return task
    profile = getattr(sandbox, "profile", None)
    if profile is None:
        return task
    from hhcortex.domain.runner import resolve_sandbox_driver

    try:
        driver = resolve_sandbox_driver(str(getattr(profile, "driver", "") or ""), runner_os)
    except Exception:
        return task
    if driver == getattr(profile, "driver", ""):
        return task
    spec = copy.copy(sandbox)
    new_profile = copy.copy(profile)
    new_profile.driver = driver
    spec.profile = new_profile
    out = copy.copy(task)
    out.sandbox = spec
    return out


def runnerMaySeeTask(runner: Any, task: Any) -> bool:
    lease_owner = str(getattr(task, "lease_owner", "") or "")
    if lease_owner != "":
        return lease_owner == str(getattr(runner, "id", "") or "")
    task_runner = str(getattr(task, "runner_id", "") or "")
    return task_runner == "" or task_runner == str(getattr(runner, "id", "") or "")


def normalizeRunnerRuntimes(reported: Any, existing: Any) -> list[Any]:
    from hhcortex.domain import runner as runner_mod
    from hhcortex.domain import user as user_mod

    models = _runner_model()
    preferences: dict[str, Any] = {}
    for item in existing or []:
        if not isinstance(item, models.RunnerRuntime):
            item = models.RunnerRuntime.from_wire(item)
        preferences[str(item.provider or "").strip().lower()] = item
    out: list[Any] = []
    for raw in reported or []:
        runtime = raw if isinstance(raw, models.RunnerRuntime) else models.RunnerRuntime.from_wire(raw)
        runtime = copy.copy(runtime)
        key = str(runtime.provider or "").strip().lower()
        previous = preferences.get(key)
        if previous is not None and previous.status == "disabled":
            runtime.status = "disabled"
        if user_mod.is_agent_cli_kind(runtime.provider) and not runner_mod.supports_runner_login(runtime.provider):
            runtime.auth_mode = "personal"
        elif previous is not None and previous.auth_mode in ("local", "personal"):
            runtime.auth_mode = previous.auth_mode
        elif str(runtime.provider or "").casefold() == "codebuddy":
            runtime.auth_mode = "personal"
        else:
            runtime.auth_mode = "local"
        out.append(runtime)
    return out


# ---------------------------------------------------------------------------
# Handler group
# ---------------------------------------------------------------------------


class RunnersHandlers(
    RunnerArtifactsMixin,
    RunnerMaintenanceMixin,
    RunnerModelsMixin,
    RunnerPreviewConnectMixin,
    RunnerPrivilegedSandboxMixin,
    RunnerProjectCredentialsMixin,
    RunnerRuntimeCheckMixin,
    RunnerWorkspaceRootMixin,
    RunnerControlConnectMixin,
    HandlerBase,
):
    """runnersHandlers: runner onboarding, task queue and daemon transport."""

    def __init__(self, server: Any, /, **dependencies: Any) -> None:
        super().__init__(server, **dependencies)
        self.runner_waiters = runnerWaiterRegistry()
        self.runner_bind_mu = threading.Lock()
        self.runner_bind_codes: dict[str, runnerBindCode] = {}
        self.runner_controls = dependencies.get("runner_controls")
        if self.runner_controls is None:
            self.runner_controls = getattr(server, "runner_controls", None)
        if self.runner_controls is None:
            self.runner_controls = RunnerControlHub()
        if server is not None:
            with contextlib.suppress(Exception):
                server.runner_controls = self.runner_controls
        if not callable(getattr(self.runner_controls, "runner_task_lookup", None)):
            store = getattr(self, "store", None)
            runners_repo = getattr(store, "runners", None) if store is not None else None
            lookup = getattr(runners_repo, "runner_task", None)
            if callable(lookup):
                with contextlib.suppress(Exception):
                    self.runner_controls.runner_task_lookup = lookup
        if not getattr(self.runner_controls, "ssh_host_lookup", None):
            store = getattr(self, "store", None)
            ssh_hosts = getattr(store, "ssh_hosts", None) if store is not None else None
            lookup = getattr(ssh_hosts, "platform_ssh_known_hosts", None)
            if callable(lookup):
                with contextlib.suppress(Exception):
                    self.runner_controls.ssh_host_lookup = lookup
        engine = getattr(self, "engine", None)
        if engine is not None and not callable(getattr(self.runner_controls, "successor", None)):
            with contextlib.suppress(Exception):
                self.runner_controls.successor = relay_runner_workspace_to_successor(engine)
        self.assistant = dependencies.get("assistant")

    # -- authentication -----------------------------------------------------

    async def runner_session_auth(self, request: Request) -> tuple[Any, Response | None]:
        raw, ok = ac.bearer_token(request)
        runner = None
        if ok and raw.startswith(runnerSessionTokenPrefix):
            digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
            runners = subrepo(self, "runners")
            if runners is not None:
                runner = await gh.await_maybe(runners.runner_session_by_hash(digest))
        if runner is None:
            return None, gh.json_response(
                {"error": "invalid runner session"},
                401,
                {"WWW-Authenticate": 'Bearer realm="AgentFlow Runner"'},
            )
        return runner, None

    async def _require_runner_task_admin(self, request: Request) -> Response | None:
        if not ac.auth_required() or await ac.is_platform_admin(request, self.server):
            return None
        return gh.json_response({"error": "只有平台管理员可以直接管理执行机器任务"}, 403)

    # -- bind codes ---------------------------------------------------------

    def consume_runner_bind_code(self, code: str) -> tuple[int, bool]:
        value = (code or "").strip()
        if not value.startswith(runnerBindCodePrefix):
            return 0, False
        now = _utc_now()
        with self.runner_bind_mu:
            entry = self.runner_bind_codes.get(value)
            if entry is None or not entry.expiresAt > now:
                if entry is not None:
                    self.runner_bind_codes.pop(value, None)
                return 0, False
            self.runner_bind_codes.pop(value, None)
            return int(entry.userID), True

    async def issue_runner_bind_code(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "请先登录后生成接入命令"}, 401)
        code = runnerBindCodePrefix + base64.urlsafe_b64encode(
            secrets.token_bytes(16)
        ).decode("ascii").rstrip("=")
        now = _utc_now()
        expires = now + dt.timedelta(seconds=runnerBindCodeTTL)
        with self.runner_bind_mu:
            for key in [
                key
                for key, entry in self.runner_bind_codes.items()
                if not entry.expiresAt > now
            ]:
                self.runner_bind_codes.pop(key, None)
            self.runner_bind_codes[code] = runnerBindCode(
                userID=int(getattr(user, "id", 0) or 0), expiresAt=expires
            )
        return gh.json_response(
            sorted_map({"code": code, "expiresAt": wire_time(expires)})
        )

    # -- registration -------------------------------------------------------

    async def resolve_runner_registrant(self, request: Request) -> tuple[int, bool]:
        provided = gh.header(request, "X-Bootstrap-Token").strip()
        if provided == "":
            raw, ok = ac.bearer_token(request)
            if ok:
                provided = raw
        if provided == "":
            return 0, False
        user_id, matched = self.consume_runner_bind_code(provided)
        if matched:
            return user_id, True
        bootstrap = runnerBootstrapToken()
        if bootstrap != "" and constantTimeEqual(provided, bootstrap):
            return 0, True
        user = await ac.request_user(request, True, self.server)
        if user is not None and int(getattr(user, "id", 0) or 0) > 0:
            return int(getattr(user, "id", 0) or 0), True
        return 0, False

    async def runner_register(self, request: Request) -> Any:
        provided = gh.header(request, "X-Bootstrap-Token").strip()
        if provided == "":
            raw, ok = ac.bearer_token(request)
            if ok:
                provided = raw
        owner, authorized = await self.resolve_runner_registrant(request)
        if not authorized:
            if provided == "" and runnerBootstrapToken() == "":
                return gh.json_response(
                    {
                        "error": "runner registration is disabled: set AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN on the server"
                    },
                    503,
                )
            if provided.startswith(runnerBindCodePrefix):
                return gh.json_response(
                    {"error": "绑定码无效、已使用或已过期：请在「个人 → 执行器」页面刷新后重新复制命令"},
                    401,
                    {"WWW-Authenticate": 'Bearer realm="AgentFlow Runner"'},
                )
            return gh.json_response(
                {"error": "invalid bind token"},
                401,
                {"WWW-Authenticate": 'Bearer realm="AgentFlow Runner"'},
            )
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            body = {}
        max_concurrency = _parse_int(body.get("maxConcurrency"), 0)
        max_concurrency = max(max_concurrency, 1)
        max_concurrency = min(max_concurrency, 32)
        models = _runner_model()
        now = _utc_now()
        labels = body.get("labels")
        if not isinstance(labels, list):
            labels = []
        runtimes_raw = body.get("runtimes")
        if not isinstance(runtimes_raw, list):
            runtimes_raw = []
        runner = models.Runner(
            name=str(body.get("name") or "").strip(),
            os=str(body.get("os") or "").strip(),
            arch=str(body.get("arch") or "").strip(),
            runner_version=str(body.get("version") or "").strip(),
            labels=[str(item) for item in labels],
            max_concurrency=max_concurrency,
            status="online",
            runtimes=normalizeRunnerRuntimes(runtimes_raw, None),
            native_sandbox_available=bool(body.get("nativeSandboxAvailable")),
            owner_user_id=int(owner),
            last_seen_at=now,
        )
        runners = subrepo(self, "runners")
        existing = None
        if runners is not None:
            existing = await gh.await_maybe(runners.runner(str(body.get("runnerId") or "").strip()))
        renew = existing is not None and int(existing.owner_user_id or 0) == int(owner)
        if renew:
            runner.id = existing.id
            runner.created_at = existing.created_at
            runner.runtimes = normalizeRunnerRuntimes(runtimes_raw, existing.runtimes)
        else:
            runner.id = "runner-" + random_id()
        plain, digest = new_runner_session_token()
        expires = now + dt.timedelta(seconds=runnerSessionTTL)
        runner.session_token_hash = digest
        runner.session_expires_at = expires
        try:
            if runners is not None:
                await gh.await_maybe(runners.register_runner(runner, renew))
        except Exception as exc:
            if _is_runner_not_found(exc):
                return gh.json_response({"error": "runner registration changed; retry"}, 409)
            return gh.json_response({"error": str(exc)}, 500)
        response: dict[str, Any] = {
            "runnerId": runner.id,
            "sessionToken": plain,
            "expiresAt": wire_time(expires),
            "heartbeatInterval": runnerHeartbeatIntervalNS,
            "leaseTTL": runnerLeaseTTLNS,
        }
        if owner > 0:
            from hhcortex.domain import constants

            response["runLimit"] = (
                existing.run_limit
                if renew and existing is not None
                else constants.DefaultRunnerRunLimit
            )
        return gh.json_response(sorted_map(response))

    # -- management endpoints ----------------------------------------------

    async def runners(self, request: Request) -> Any:
        project_id = gh.query(request, "projectId").strip()
        mine = gh.query(request, "mine").strip() == "1"
        user = await ac.request_user(request, True, self.server)
        signed_in = user is not None
        runners = subrepo(self, "runners")
        if not mine and project_id == "" and (
            not signed_in or await ac.is_platform_admin(request, self.server)
        ):
            domain_runner = _runner_domain()
            raw_list = []
            if runners is not None:
                raw_list = list(await gh.await_maybe(runners.runners()) or [])
            public_fn = getattr(domain_runner, "public_runners", None)
            if callable(public_fn):
                items = list(public_fn(raw_list))
            else:
                items = [_runner_public(item) for item in raw_list]
            if not signed_in:
                for item in items:
                    item.shared_project_ids = []
                    item.login_models = {}
            return gh.json_response([wire_obj(item) for item in items])
        if not signed_in:
            return gh.json_response({"error": "请先登录后查看执行机器"}, 401)
        if mine:
            project_id = ""
        user_id = int(getattr(user, "id", 0) or 0)
        views = []
        if runners is not None:
            views = list(await gh.await_maybe(runners.runners_for_user(user_id, project_id)) or [])
        loads: dict[str, Any] = {}
        if mine or project_id != "":
            ids = [str(view.runner.id) for view in views]
            runs = subrepo(self, "runs")
            try:
                if runs is not None:
                    loads = await gh.await_maybe(runs.runner_load_snapshots(ids)) or {}
            except Exception as exc:
                return gh.respond(exc)
        out: list[dict[str, Any]] = []
        for view in views:
            runner = view.runner
            view_runner = runner_view_for_user(runner, user_id)
            view.runner = view_runner
            load = loads.get(str(runner.id)) if isinstance(loads, dict) else None
            if load is not None:
                view.load = load
            out.append(wire_obj(view))
        return gh.json_response(out)

    async def platform_runner_status(self, project_id: str, can_edit: bool) -> Any:
        from hhcortex.domain import constants, models

        runs = subrepo(self, "runs")
        runners = subrepo(self, "runners")
        loads: dict[str, Any] = {}
        if runs is not None:
            loads = await gh.await_maybe(runs.load_snapshots([])) or {}
        allowed = False
        run_limit = 0
        if runners is not None:
            allowed = bool(await gh.await_maybe(runners.platform_runner_privileged_sandbox()))
            run_limit = int(await gh.await_maybe(runners.platform_runner_run_limit()) or 0)
        load = loads.get("platform") if isinstance(loads, dict) else None
        if load is None:
            load = models.RunnerLoad()
        status = models.PlatformRunnerStatus(
            name=constants.PlatformRunnerName,
            status=constants.RunnerStatusOffline,
            run_limit=run_limit,
            can_edit_limit=can_edit,
            cloud_pool=False,
            cloud_pool_online=0,
            load=load,
            allow_privileged_sandbox=allowed,
        )
        engine = self.engine
        if engine is not None:
            cloud = getattr(engine, "cloud_pool_status", None) or getattr(engine, "CloudPoolStatus", None)
            if callable(cloud):
                configured, count = await gh.await_maybe(cloud())
                status.cloud_pool = bool(configured)
                status.cloud_pool_online = int(count or 0)
            online = getattr(engine, "platform_runner_online", None) or getattr(
                engine, "PlatformRunnerOnline", None
            )
            if callable(online) and await gh.await_maybe(online(project_id)):
                status.status = constants.RunnerStatusOnline
        return status

    async def runner_default(self, request: Request) -> Any:
        from hhcortex.domain import constants, models

        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        project_id = gh.query(request, "projectId").strip()
        runners = subrepo(self, "runners")
        defaults = None
        if runners is not None:
            if gh.query(request, "conversation") == "1":
                defaults = await gh.await_maybe(
                    runners.resolve_conversation_runner_defaults(int(user.id), project_id)
                )
            else:
                defaults = await gh.await_maybe(
                    runners.resolve_runner_defaults(int(user.id), project_id)
                )
        if defaults is None:
            from hhcortex.repo.runners import RunnerDefaults

            defaults = RunnerDefaults(runner=models.Runner())
        runner = defaults.runner or models.Runner()
        try:
            platform = await self.platform_runner_status(
                project_id, await ac.is_platform_admin(request, self.server)
            )
        except Exception as exc:
            return gh.respond(exc)
        result: dict[str, Any] = {
            "runnerId": runner.id,
            "runner": wire_obj(runner_view_for_user(runner, int(user.id))),
            "online": runner.status == constants.RunnerStatusOnline,
            "cloudPool": {
                "configured": platform.cloud_pool,
                "online": platform.cloud_pool_online,
            },
            "platformRunner": platform.to_wire(),
            "minRunnerVersion": constants.RunnerVersionDefaultSelection,
            "minPrivilegedSandboxRunnerVersion": constants.RunnerVersionPrivilegedSandbox,
        }
        if project_id != "":
            result["personalRunnerId"] = defaults.personal_runner_id
            result["projectRunnerId"] = defaults.project_runner_id
            result["projectRunnerMode"] = defaults.project_runner_mode
        return gh.json_response(sorted_map(result))

    async def runner_shared_projects_set(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        raw_ids = body.get("projectIds") if isinstance(body, dict) else None
        if raw_ids is None:
            return gh.json_response(
                {"error": "请提供 projectIds，空数组表示取消共享"}, 400
            )
        if not isinstance(raw_ids, list):
            return gh.json_response({"error": "projectIds must be an array"}, 400)
        project_ids = [str(item) for item in raw_ids]
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.set_runner_shared_projects(
                        path_param(request, "id").strip(), int(user.id), project_ids
                    )
                )
        except Exception as exc:
            if _is_runner_project_denied(exc):
                return gh.json_response({"error": "只能共享给你有写权限的项目"}, 403)
            return self.runner_preference_error(exc)
        return gh.json_response({"ok": True})

    def runner_preference_error(self, err: BaseException) -> Response:
        if _is_runner_not_found(err):
            return gh.json_response({"error": "执行机器不存在"}, 404)
        if (
            _is_runner_share_forbidden(err)
            or _is_runner_project_denied(err)
            or _is_runner_rename_forbidden(err)
        ):
            return gh.json_response({"error": str(err)}, 403)
        return gh.json_response({"error": str(err)}, 500)

    async def runner_name_set(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        raw_name = body.get("name") if isinstance(body, dict) else None
        name = str(raw_name or "").strip()
        if (
            name == ""
            or len(name) > 120
            or any(unicodedata.category(ch) == "Cc" for ch in name)
        ):
            return gh.json_response(
                {"error": "执行机器名称须为 1 到 120 个字符，且不能包含控制字符"}, 400
            )
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.set_runner_display_name(
                        path_param(request, "id").strip(), int(user.id), name
                    )
                )
        except Exception as exc:
            return self.runner_preference_error(exc)
        return gh.json_response({"name": name})

    async def runner_remove(self, request: Request) -> Any:
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
        if runner is None:
            return gh.json_response({"ok": True})
        if int(runner.owner_user_id or 0) != int(user.id):
            return gh.json_response({"error": "只能移除自己绑定的执行机器"}, 403)
        if runner.status == "online":
            return gh.json_response(
                {"error": "机器在线，请先在该机器上执行卸载命令，或停止后再移除"}, 409
            )
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.deregister_runner(runner.id, _utc_now())
                )
        except Exception as exc:
            if not _is_runner_not_found(exc):
                return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response({"ok": True})

    async def runner_run_limit_set(self, request: Request) -> Any:
        from hhcortex.domain import constants

        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        raw = await self._decode_run_limit(request)
        if isinstance(raw, Response):
            return raw
        run_limit = raw
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(path_param(request, "id").strip()))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404)
        if int(runner.owner_user_id or 0) == 0 or int(runner.owner_user_id or 0) != int(user.id):
            return gh.json_response({"error": "只能设置自己绑定的执行机器"}, 403)
        previous = int(runner.run_limit or 0)
        try:
            if runners is not None:
                await gh.await_maybe(runners.set_runner_run_limit(runner.id, run_limit))
        except Exception as exc:
            if _is_runner_not_found(exc):
                return gh.json_response({"error": "执行机器不存在"}, 404)
            return gh.json_response({"error": str(exc)}, 500)
        controls = self.runner_controls
        if controls is not None and previous != run_limit:
            _send_control_message(
                controls, runner.id, RunnerControlMessage(type="heartbeat.request")
            )
        engine = self.engine
        if engine is not None and (
            run_limit == 0 or (previous > 0 and run_limit > previous)
        ):
            promote = getattr(engine, "promote_queued_runs_async", None) or getattr(
                engine, "PromoteQueuedRunsAsync", None
            )
            if callable(promote):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(promote())
        updated = None
        if runners is not None:
            updated = await gh.await_maybe(runners.runner(runner.id))
        if updated is None:
            updated = copy.copy(runner)
            updated.run_limit = run_limit
        updated.status = updated.status or constants.RunnerStatusOffline
        return gh.json_response(wire_obj(_runner_public(updated)))

    async def _decode_run_limit(self, request: Request) -> Any:
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        raw = body.get("runLimit") if isinstance(body, dict) else None
        if isinstance(raw, bool) or raw is None or not isinstance(raw, int) or raw < 0:
            return gh.json_response(
                {"error": "runLimit 需为非负整数，0 表示不限制"}, 400
            )
        return raw

    async def platform_runner_run_limit_set(self, request: Request) -> Any:
        denied = await ac.platform_admin_write(request, self.server)
        if denied is not None:
            return denied
        user = await ac.request_user(request, True, self.server)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": "只有平台管理员可以执行该操作"}, 403)
        decoded = await self._decode_run_limit(request)
        if isinstance(decoded, Response):
            return decoded
        run_limit = decoded
        runners = subrepo(self, "runners")
        previous = 0
        if runners is not None:
            previous = int(await gh.await_maybe(runners.platform_runner_run_limit()) or 0)
            try:
                await gh.await_maybe(
                    runners.set_platform_runner_run_limit(run_limit, int(user.id))
                )
            except Exception as exc:
                return gh.respond(exc)
        engine = self.engine
        if engine is not None and (
            run_limit == 0 or (previous > 0 and run_limit > previous)
        ):
            promote = getattr(engine, "promote_queued_runs_async", None) or getattr(
                engine, "PromoteQueuedRunsAsync", None
            )
            if callable(promote):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(promote())
        try:
            status = await self.platform_runner_status(
                gh.query(request, "projectId").strip(), True
            )
        except Exception as exc:
            return gh.respond(exc)
        return gh.json_response(wire_obj(status))

    async def runner_default_set(self, request: Request) -> Any:
        from hhcortex.domain import constants

        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            body = {}
        runner_id = str(body.get("runnerId") or "").strip()
        project_id = gh.query(request, "projectId").strip()
        mode = str(body.get("mode") or "").strip()
        if mode not in (
            "",
            constants.RunnerSelectionModeAuto,
            constants.RunnerSelectionModePlatform,
        ):
            return gh.json_response({"error": "无效的项目执行模式"}, 400)
        if mode != "":
            if project_id == "":
                return gh.json_response({"error": "仅支持按项目配置执行模式"}, 400)
            if runner_id != "":
                return gh.json_response(
                    {"error": "执行模式与指定执行机器只能选择一项"}, 400
                )
        runners = subrepo(self, "runners")
        user_id = int(getattr(user, "id", 0) or 0)
        if runner_id != "":
            runner = None
            if runners is not None:
                runner = await gh.await_maybe(runners.runner(runner_id))
            if runner is None:
                return gh.json_response({"error": "执行机器不存在"}, 404)
            if project_id == "" and int(runner.owner_user_id or 0) != user_id:
                return gh.json_response({"error": "只能选择自己绑定的执行机器"}, 403)
            can_use = True
            if project_id != "" and runners is not None:
                can_use = bool(
                    await gh.await_maybe(runners.can_use_runner(runner, project_id, user_id))
                )
            if project_id != "" and not can_use:
                return self.runner_preference_error(_runner_project_denied_error())
            blocker = _runner_domain().runner_default_selection_blocker(runner)
            if blocker != "":
                return gh.json_response({"error": blocker}, 409)
        if project_id != "":
            try:
                if runners is not None:
                    await gh.await_maybe(
                        runners.set_project_runner_preference(
                            user_id, project_id, runner_id, mode
                        )
                    )
            except Exception as exc:
                return self.runner_preference_error(exc)
            message = "已设为你在此项目的默认执行机器"
            if mode == constants.RunnerSelectionModeAuto:
                message = "已开启此项目 LOOP 自动分配"
            elif mode == constants.RunnerSelectionModePlatform:
                message = "已设为此项目使用平台执行机器"
            elif runner_id == "":
                message = "已清除此项目的默认执行机器"
            defaults = None
            if runners is not None:
                defaults = await gh.await_maybe(
                    runners.resolve_runner_defaults(user_id, project_id)
                )
            resolved_runner_id = ""
            project_mode = ""
            if defaults is not None:
                resolved_runner_id = str(getattr(defaults.runner, "id", "") or "")
                project_mode = str(defaults.project_runner_mode or "")
            return gh.json_response(
                sorted_map(
                    {
                        "runnerId": resolved_runner_id,
                        "projectRunnerMode": project_mode,
                        "message": message,
                    }
                )
            )
        try:
            if runners is not None:
                await gh.await_maybe(runners.set_default_runner(user_id, runner_id, _utc_now()))
        except Exception as exc:
            if _is_runner_not_found(exc):
                return gh.json_response({"error": "执行机器不存在"}, 404)
            return gh.json_response({"error": str(exc)}, 500)
        if runner_id == "":
            return gh.json_response(
                sorted_map(
                    {
                        "runnerId": "",
                        "projectRunnerMode": "",
                        "message": "已切回云端执行",
                    }
                )
            )
        return gh.json_response(
            sorted_map(
                {
                    "runnerId": runner_id,
                    "projectRunnerMode": "",
                    "message": "已设为默认执行机器，你的任务和沙箱将在这台机器上执行",
                }
            )
        )

    async def runner_runtime_status(self, request: Request) -> Any:
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            body = {}
        runner_id = str(body.get("runnerId") or "").strip()
        provider = str(body.get("provider") or "").strip()
        status = str(body.get("status") or "").strip()
        auth_mode = str(body.get("authMode") or "").strip()
        if runner_id == "" or provider == "":
            return gh.json_response({"error": "runnerId 和 provider 不能为空"}, 400)
        if status == "" and auth_mode == "":
            return gh.json_response({"error": "status 和 authMode 至少提供一个"}, 400)
        user = await ac.request_user(request, True, self.server)
        if user is None:
            return gh.json_response({"error": "请先登录后管理执行机器"}, 401)
        runners = subrepo(self, "runners")
        runner = None
        if runners is not None:
            runner = await gh.await_maybe(runners.runner(runner_id))
        if runner is None:
            return gh.json_response({"error": "执行机器不存在"}, 404)
        if int(runner.owner_user_id or 0) != int(user.id):
            return gh.json_response({"error": "只能管理自己绑定的执行机器"}, 403)
        now = _utc_now()
        if status != "":
            try:
                if runners is not None:
                    await gh.await_maybe(
                        runners.set_runner_runtime_status(runner_id, provider, status, now)
                    )
            except Exception as exc:
                if _is_runner_not_found(exc):
                    return gh.json_response({"error": "执行机器不存在"}, 404)
                return gh.json_response({"error": str(exc)}, 400)
        if auth_mode != "":
            try:
                if runners is not None:
                    await gh.await_maybe(
                        runners.set_runner_runtime_auth_mode(
                            runner_id, provider, auth_mode, now
                        )
                    )
            except Exception as exc:
                if _is_runner_not_found(exc):
                    return gh.json_response({"error": "执行机器不存在"}, 404)
                return gh.json_response({"error": str(exc)}, 400)
        updated = None
        if runners is not None:
            updated = await gh.await_maybe(runners.runner(runner_id))
        if updated is None:
            updated = runner
        return gh.json_response(wire_obj(_runner_public(updated)))

    async def runner_disconnect(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(runners.mark_runner_offline(runner.id, _utc_now()))
        except Exception as exc:
            if not _is_runner_not_found(exc):
                return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response({"ok": True})

    async def runner_deregister(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(runners.deregister_runner(runner.id, _utc_now()))
        except Exception as exc:
            if not _is_runner_not_found(exc):
                return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response({"ok": True})

    # -- heartbeat ----------------------------------------------------------

    async def runner_heartbeat(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        models = _runner_model()
        try:
            heartbeat = await gh.decode(request, models.RunnerHeartbeat)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        now = _utc_now()
        expires = now + dt.timedelta(seconds=runnerSessionTTL)
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.runner_heartbeat(runner.id, heartbeat, now, expires)
                )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        response: dict[str, Any] = {
            "ok": True,
            "serverTime": wire_time(now),
            "expiresAt": wire_time(expires),
        }
        if int(runner.owner_user_id or 0) > 0:
            response["runLimit"] = int(runner.run_limit or 0)
        return gh.json_response(sorted_map(response))

    # -- task collection ----------------------------------------------------

    async def runner_tasks_collection(self, request: Request) -> Any:
        denied = await self._require_runner_task_admin(request)
        if denied is not None:
            return denied
        method = request.method.upper()
        runners = subrepo(self, "runners")
        if method == "GET":
            tasks = []
            if runners is not None:
                tasks = list(await gh.await_maybe(runners.runner_tasks()) or [])
            out: list[dict[str, Any]] = []
            for task in tasks:
                public = _runner_public_task(task)
                public.prompt = _truncate_prompt(str(getattr(public, "prompt", "") or ""))
                out.append(_wire_task(public))
            return gh.json_response(out)
        from hhcortex.domain import constants, models

        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            body = {}
        provider = str(body.get("provider") or "").strip()
        if provider == "":
            return gh.json_response({"error": "provider 不能为空"}, 400)
        prompt = str(body.get("prompt") or "")
        if prompt.strip() == "":
            return gh.json_response({"error": "prompt 不能为空"}, 400)
        max_attempts = _parse_int(body.get("maxAttempts"), 0)
        max_attempts = max(max_attempts, 1)
        max_attempts = min(max_attempts, 5)
        args = body.get("args")
        if not isinstance(args, list):
            args = []
        task = models.RunnerTask(
            id="rt-" + random_id(),
            runner_id=str(body.get("runnerId") or "").strip(),
            provider=provider,
            prompt=prompt,
            workspace=str(body.get("workspace") or "").strip(),
            args=[str(item) for item in args],
            status=constants.RunnerTaskQueued,
            max_attempts=max_attempts,
        )
        try:
            if runners is not None:
                await gh.await_maybe(runners.put_runner_task(task))
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        created = None
        if runners is not None:
            created = await gh.await_maybe(runners.runner_task(task.id))
        if created is None:
            created = task
        self.runner_waiters.notify([task.provider])
        return gh.json_response(_wire_task(created), 201)

    # -- long-poll claim ----------------------------------------------------

    async def runner_task_claim(self, request: Request) -> Any:
        return await _runner_task_claim(self, request)

    async def runner_task_get(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        task = None
        if runners is not None:
            task = await gh.await_maybe(runners.runner_task(path_param(request, "id")))
        if task is None or not runnerMaySeeTask(runner, task):
            return gh.empty_response(404)
        resolved = resolveRunnerTaskSandbox(task, str(getattr(runner, "os", "") or ""))
        return gh.json_response(_wire_task(_runner_public_task(resolved)))

    async def runner_task_cancel(self, request: Request) -> Any:
        denied = await self._require_runner_task_admin(request)
        if denied is not None:
            return denied
        task_id = path_param(request, "id")
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(runners.cancel_runner_task(task_id, _utc_now()))
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        _notify_runner_task_changed(self.engine, task_id)
        return gh.json_response({"ok": True})

    async def runner_task_events_out(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        task = None
        if runners is not None:
            task = await gh.await_maybe(runners.runner_task(path_param(request, "id")))
        if task is None or not runnerMaySeeTask(runner, task):
            return gh.empty_response(404)
        events = []
        if runners is not None:
            events = list(await gh.await_maybe(runners.runner_task_events(task.id)) or [])
        return gh.json_response([_wire_task(item) for item in events])

    async def runner_task_start(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.start_runner_task(path_param(request, "id"), runner.id, _utc_now())
                )
        except Exception as exc:
            if _is_lease_lost(exc):
                return gh.json_response({"error": "task lease lost"}, 409)
            return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response({"ok": True})

    async def runner_task_lease_renew(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        now = _utc_now()
        try:
            desired = ""
            if runners is not None:
                desired = str(
                    await gh.await_maybe(
                        runners.renew_runner_task_lease(
                            path_param(request, "id"),
                            runner.id,
                            dt.timedelta(seconds=runnerTaskLeaseTTL),
                            now,
                        )
                    )
                    or ""
                )
        except Exception as exc:
            if _is_lease_lost(exc):
                return gh.json_response({"error": "task lease lost"}, 409)
            return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response(
            sorted_map(
                {
                    "leaseUntil": wire_time(now + dt.timedelta(seconds=runnerTaskLeaseTTL)),
                    "desiredState": desired,
                }
            )
        )

    async def runner_task_events_ingest(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        task_id = path_param(request, "id")
        runners = subrepo(self, "runners")
        task = None
        if runners is not None:
            task = await gh.await_maybe(runners.runner_task(task_id))
        if task is None:
            return gh.empty_response(404)
        if str(task.lease_owner or "") != str(runner.id) or task.status not in (
            "leased",
            "running",
        ):
            return gh.json_response({"error": "task lease lost"}, 409)
        models = _runner_model()
        try:
            body = await gh.decode(request, None)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        raw_events = body.get("events") if isinstance(body, dict) else None
        if raw_events is None:
            raw_events = []
        if not isinstance(raw_events, list):
            return gh.json_response({"error": "events must be an array"}, 400)
        if len(raw_events) == 0:
            return gh.json_response({"accepted": 0})
        if len(raw_events) > 500:
            return gh.json_response({"error": "单批事件数量不能超过 500"}, 400)
        events = []
        now = _utc_now()
        try:
            for raw in raw_events:
                event = (
                    raw
                    if isinstance(raw, models.RunnerTaskEvent)
                    else models.RunnerTaskEvent.from_wire(raw)
                )
                if str(event.type or "") == "":
                    event.type = "stdout"
                if _is_zero_time(event.ts):
                    event.ts = now
                events.append(event)
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        try:
            accepted = 0
            if runners is not None:
                accepted = int(
                    await gh.await_maybe(runners.append_runner_task_events(task_id, events))
                    or 0
                )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        return gh.json_response({"accepted": accepted})

    async def runner_task_complete(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        from hhcortex.domain import constants, models

        try:
            body = await gh.decode_limit(request, None, 16 << 20)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        if not isinstance(body, dict):
            body = {}
        status = str(body.get("status") or "")
        if status == "":
            status = constants.RunnerTaskSuccess
        exit_code = body.get("exitCode")
        if exit_code is not None and (
            isinstance(exit_code, bool) or not isinstance(exit_code, int)
        ):
            return gh.json_response({"error": "exitCode must be an integer"}, 400)
        result = str(body.get("result") or "")
        error_text = str(body.get("error") or "")
        raw_artifacts = body.get("artifacts")
        artifacts: dict[str, str] | None = None
        if isinstance(raw_artifacts, dict):
            artifacts = {str(key): str(value) for key, value in raw_artifacts.items()}
        elif raw_artifacts is not None:
            return gh.json_response({"error": "artifacts must be an object"}, 400)
        if artifacts is not None and len(artifacts) > 64:
            return gh.json_response({"error": "单次最多上报 64 个产物文件"}, 400)
        for name, content in (artifacts or {}).items():
            if len(content.encode("utf-8")) > 1 << 20:
                return gh.json_response(
                    {"error": f"产物 {name} 超过 1MB 上传限制"}, 400
                )
        raw_outputs = body.get("outputs")
        outputs = None
        if raw_outputs is not None:
            try:
                outputs = (
                    raw_outputs
                    if isinstance(raw_outputs, models.RunnerTaskOutputs)
                    else models.RunnerTaskOutputs.from_wire(raw_outputs)
                )
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 400)
        message = validateRunnerTaskOutputs(outputs)
        if message != "":
            return gh.json_response({"error": message}, 400)
        if outputs is not None and (
            len(getattr(outputs, "file_blobs", None) or {}) != 0
            or len(getattr(outputs, "file_errors", None) or {}) != 0
        ):
            error_response = await self.validate_runner_output_transfer(
                request, str(runner.id), outputs
            )
            if error_response is not None:
                return error_response
        task_id = path_param(request, "id")
        runners = subrepo(self, "runners")
        try:
            if runners is not None:
                await gh.await_maybe(
                    runners.complete_runner_task(
                        task_id,
                        str(runner.id),
                        status,
                        exit_code,
                        result,
                        error_text,
                        artifacts,
                        outputs,
                        _utc_now(),
                    )
                )
        except Exception as exc:
            if _is_lease_lost(exc):
                return gh.json_response({"error": "task lease lost"}, 409)
            return gh.json_response({"error": str(exc)}, 500)
        _notify_runner_task_changed(self.engine, task_id)
        task = None
        if runners is not None:
            task = await gh.await_maybe(runners.runner_task(task_id))
        if task is not None and self.engine is not None:
            completed = getattr(self.engine, "on_runner_task_completed", None) or getattr(
                self.engine, "OnRunnerTaskCompleted", None
            )
            if callable(completed):
                with contextlib.suppress(Exception):
                    await gh.await_maybe(completed(task))
        return gh.json_response({"ok": True})

    async def runner_task_control(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        runners = subrepo(self, "runners")
        task = None
        if runners is not None:
            task = await gh.await_maybe(runners.runner_task_control(path_param(request, "id")))
        if task is None:
            return gh.empty_response(404)
        if str(task.lease_owner or "") != str(runner.id):
            return gh.json_response({"error": "task lease lost"}, 409)
        return gh.json_response(
            sorted_map(
                {
                    "desiredState": str(task.desired_state or ""),
                    "status": str(task.status or ""),
                    "leaseOwner": str(task.lease_owner or ""),
                }
            )
        )

    # -- preview uploads ----------------------------------------------------

    async def runner_preview_content(self, request: Request) -> Any:
        runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        svc = _preview_service(self.engine)
        if svc is None:
            return gh.json_response({"error": "preview is not enabled"}, 404)
        token = gh.header(request, "X-Preview-Upload-Token").strip()
        if token == "":
            return gh.json_response({"error": "preview upload token required"}, 401)
        config_fn = getattr(svc, "config", None)
        cfg = config_fn() if callable(config_fn) else getattr(svc, "cfg", None)
        max_compressed = int(getattr(cfg, "max_compressed", 0) or 0)
        try:
            body = await gh._read_body_limited(request, max_compressed + 1)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, 400)
        try:
            await gh.await_maybe(
                svc.accept_upload(
                    path_param(request, "previewId"),
                    str(runner.id),
                    token,
                    body,
                    ctx=request,
                )
            )
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 400)
        return gh.json_response({"ok": True})

    async def runner_preview_complete(self, request: Request) -> Any:
        _runner, error = await self.runner_session_auth(request)
        if error is not None:
            return error
        with contextlib.suppress(Exception):
            await gh._read_body_limited(request, 1 << 20)
        return gh.json_response({"ok": True})


# ---------------------------------------------------------------------------
# Claim implementation (kept separate so the handler class reads top-down)
# ---------------------------------------------------------------------------


async def _runner_task_claim(self: RunnersHandlers, request: Request) -> Any:
    runner, error = await self.runner_session_auth(request)
    if error is not None:
        return error
    from hhcortex.domain import assets, constants

    try:
        body = await gh.decode(request, None)
    except gh.HTTPError as exc:
        return gh.respond(exc)
    if not isinstance(body, dict):
        body = {}
    raw_runtimes = body.get("availableRuntimes")
    if not isinstance(raw_runtimes, list) or len(raw_runtimes) == 0:
        return gh.json_response({"error": "availableRuntimes 不能为空"}, 400)
    available_runtimes = [str(item) for item in raw_runtimes]
    capacity = _parse_int(body.get("capacity"), 0)
    if capacity <= 0:
        capacity = 1
    preflight = bool(body.get("preflight"))
    no_wait = bool(body.get("noWait"))
    supports_known_hosts = bool(body.get("supportsGitSshKnownHosts"))
    supports_docker_limits = bool(body.get("supportsDockerSandboxLimits"))
    runners = subrepo(self, "runners")
    lease_ttl = dt.timedelta(seconds=runnerTaskLeaseTTL)

    async def claim_or_signal() -> tuple[Any, bool]:
        if preflight:
            available = False
            if runners is not None:
                available = bool(
                    await gh.await_maybe(
                        runners.runner_task_available(str(runner.id), available_runtimes)
                    )
                )
            return None, available
        while True:
            task, claimed = None, False
            if runners is not None:
                task, claimed = await gh.await_maybe(
                    runners.claim_runner_task(
                        str(runner.id), available_runtimes, _utc_now(), lease_ttl
                    )
                )
            if not claimed or task is None or getattr(task, "sandbox", None) is None:
                return task, claimed
            profile = task.sandbox.profile
            error_text = ""
            if bool(getattr(profile, "privileged", False)) and gh.header(
                request, constants.RunnerPrivilegedSandboxHeader
            ) != "1":
                error_text = constants.RunnerPrivilegedSandboxUpgradeMessage
            elif assets.sandbox_has_cpu_memory_limits(profile) and not supports_docker_limits:
                error_text = constants.RunnerDockerSandboxLimitsUpgradeMessage
            elif str(getattr(task, "run_id", "") or "") != "" and str(
                getattr(task, "action", "") or ""
            ) == "":
                try:
                    assets.validate_frozen_sandbox(profile)
                except Exception as exc:
                    error_text = str(exc)
                if error_text == "":
                    try:
                        env = await self.runner_task_project_credential_env(
                            request, task, runner
                        )
                        task.project_credential_env = dict(env or {})
                    except Exception as exc:
                        error_text = str(exc)
            if error_text != "":
                if runners is not None:
                    await gh.await_maybe(
                        runners.complete_runner_task(
                            task.id,
                            str(runner.id),
                            constants.RunnerTaskFailed,
                            None,
                            "",
                            error_text,
                            None,
                            None,
                            _utc_now(),
                        )
                    )
                continue
            return task, True

    async def respond(task: Any) -> Response:
        if preflight:
            return gh.json_response({"taskAvailable": True}, 200)
        headers: dict[str, str] = {}
        if getattr(task, "project_credential_env", None):
            headers["Cache-Control"] = "no-store"
        invocation = getattr(task, "invocation", None)
        if invocation is not None:
            ssh_user_id = int(getattr(invocation, "git_ssh_user_id", 0) or 0)
            from hhcortex.domain.runner import (
                runner_filter_git_http_credentials,
                runner_invocation_git_ssh_remotes,
            )

            remotes = runner_invocation_git_ssh_remotes(invocation)
            if (
                ssh_user_id > 0
                and runner_supports(runner, "runner_supports_git_ssh", "RunnerVersionGitSSH", "0.9.3")
                and len(remotes) > 0
            ):
                users = subrepo(self, "users")
                keys: dict[str, str] = {}
                if users is not None:
                    keys = dict(
                        await gh.await_maybe(
                            users.git_ssh_keys_for_remotes(ssh_user_id, remotes)
                        )
                        or {}
                    )
                invocation.git_ssh_keys = keys
                if supports_known_hosts:
                    task.git_ssh_known_hosts = await _ssh_known_hosts_for_keys(self, keys)
                invocation.git_ssh_user_id = 0
                headers["Cache-Control"] = "no-store"
            http_user_id = int(getattr(invocation, "git_http_user_id", 0) or 0)
            if http_user_id > 0 and runner_supports(
                runner, "runner_supports_git_http", "RunnerVersionGitHTTP", "0.11.0"
            ):
                users = subrepo(self, "users")
                secrets_map: dict[str, Any] = {}
                if users is not None:
                    secrets_map = dict(
                        await gh.await_maybe(
                            users.git_http_credential_secrets(http_user_id)
                        )
                        or {}
                    )
                invocation.git_http_credentials = runner_filter_git_http_credentials(
                    runner, secrets_map
                )
                invocation.git_http_user_id = 0
                headers["Cache-Control"] = "no-store"
        resolved = resolveRunnerTaskSandbox(task, str(getattr(runner, "os", "") or ""))
        return gh.json_response({"task": resolved.to_wire()}, 200, headers)

    loop = asyncio.get_running_loop()
    deadline = loop.time() + runnerLongPollTimeout()
    while True:
        if capacity <= 0:
            return gh.empty_response(204)
        try:
            task, claimed = await claim_or_signal()
        except Exception as exc:
            return gh.json_response({"error": str(exc)}, 500)
        if claimed:
            try:
                return await respond(task)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 500)
        if no_wait:
            return gh.empty_response(204)
        remaining = deadline - loop.time()
        if remaining <= 0:
            return gh.empty_response(204)
        waiter = self.runner_waiters.register(available_runtimes)
        try:
            task, claimed = await claim_or_signal()
        except Exception as exc:
            self.runner_waiters.unregister(waiter)
            return gh.json_response({"error": str(exc)}, 500)
        if claimed:
            self.runner_waiters.unregister(waiter)
            try:
                return await respond(task)
            except Exception as exc:
                return gh.json_response({"error": str(exc)}, 500)
        wait_for = min(runnerDBPollInterval(), max(remaining, 0.0))
        try:
            if wait_for > 0:
                await asyncio.wait_for(waiter.event.wait(), timeout=wait_for)
        except TimeoutError:
            pass
        finally:
            self.runner_waiters.unregister(waiter)
        with contextlib.suppress(Exception):
            if await request.is_disconnected():
                return gh.empty_response(204)


RunnersHandlers.runner_task_claim = _runner_task_claim  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------


async def _ssh_known_hosts_for_keys(handler: Any, key_sets: dict[str, str]) -> Any:
    from hhcortex.domain import models

    try:
        from hhcortex.gitwork import ssh as gitssh

        scopes = gitssh.ssh_known_host_scopes([key_sets])
        if not scopes:
            return None
        registry: bytes = b""
        ssh_hosts = subrepo(handler, "ssh_hosts")
        if ssh_hosts is not None:
            loader = getattr(ssh_hosts, "platform_ssh_known_hosts", None)
            if callable(loader):
                registry = bytes(await gh.await_maybe(loader(scopes)) or b"")
        ctx = gitssh.with_ssh_known_hosts_lookup(
            None, lambda _ctx, _scopes: registry
        )
        return gitssh.ssh_known_hosts_for_keys(ctx, key_sets)
    except Exception:
        return models.GitSSHKnownHosts(read_failed=True)


def _preview_service(engine: Any) -> Any:
    if engine is None:
        return None
    getter = getattr(engine, "Preview", None)
    svc = None
    if callable(getter):
        with contextlib.suppress(Exception):
            svc = getter()
    if svc is None:
        candidate = getattr(engine, "preview", None)
        svc = candidate
    if callable(svc) and not hasattr(svc, "accept_upload"):
        with contextlib.suppress(Exception):
            svc = svc()
    if svc is not None and not hasattr(svc, "accept_upload"):
        return None
    return svc


def _send_control_message(controls: Any, runner_id: str, message: Any) -> bool:
    sender = getattr(controls, "send_message", None) or getattr(controls, "SendMessage", None)
    if not callable(sender):
        return False
    try:
        sender(runner_id, message)
        return True
    except Exception:
        return False


def _notify_runner_task_changed(engine: Any, task_id: str) -> None:
    if engine is None:
        return
    notify = getattr(engine, "notify_runner_task_changed", None) or getattr(
        engine, "NotifyRunnerTaskChanged", None
    )
    if callable(notify):
        with contextlib.suppress(Exception):
            notify(task_id)


def _is_runner_not_found(exc: BaseException) -> bool:
    return type(exc).__name__ == "RunnerNotFoundError"


def _is_runner_project_denied(exc: BaseException) -> bool:
    return type(exc).__name__ == "RunnerProjectDeniedError"


def _is_runner_share_forbidden(exc: BaseException) -> bool:
    return type(exc).__name__ == "RunnerShareForbiddenError"


def _is_runner_rename_forbidden(exc: BaseException) -> bool:
    return type(exc).__name__ == "RunnerRenameForbiddenError"


def _is_lease_lost(exc: BaseException) -> bool:
    return type(exc).__name__ == "RunnerTaskLeaseLostError"


def _runner_project_denied_error() -> BaseException:
    try:
        from hhcortex.repo.runners import RunnerProjectDeniedError

        return RunnerProjectDeniedError()
    except Exception:
        return RuntimeError("执行机器未向该项目共享，或你没有该项目的执行权限")


def startRunnerSweeper(handler: RunnersHandlers) -> asyncio.Task | None:
    """Start the background sweeper that expires leases and silent runners."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return None

    async def sweep() -> None:
        while True:
            await asyncio.sleep(runnerSweepInterval)
            runners = subrepo(handler, "runners")
            if runners is None:
                continue
            now = _utc_now()
            try:
                await gh.await_maybe(
                    runners.mark_offline_runners(
                        dt.timedelta(seconds=runnerOfflineThreshold), now
                    )
                )
                recovered = list(
                    await gh.await_maybe(runners.expire_runner_tasks(now)) or []
                )
            except Exception:
                continue
            for task in recovered:
                _notify_runner_task_changed(
                    handler.engine,
                    str(getattr(task, "id", "") or ""),
                )
    return loop.create_task(sweep())


def runners_handler(server: Any) -> RunnersHandlers:
    handlers = getattr(server, "handlers", None)
    handler = handlers.get("runners") if isinstance(handlers, dict) else None
    if handler is None:
        handler = getattr(server, "runners", None)
    if not isinstance(handler, RunnersHandlers):
        handler = RunnersHandlers(server)
    if isinstance(handlers, dict):
        handlers["runners"] = handler
    with contextlib.suppress(Exception):
        server.runners = handler
    return handler


def register_routes(server: Any) -> None:
    handler = runners_handler(server)
    # --- Runner management plane ---
    server.get("/api/runners", handler.runners)
    server.post("/api/runners/register", handler.runner_register)
    server.post("/api/runners/deregister", handler.runner_deregister)
    server.post("/api/runners/disconnect", handler.runner_disconnect)
    server.post("/api/runners/bind-codes", handler.issue_runner_bind_code)
    server.get("/api/runners/default", handler.runner_default)
    server.put("/api/runners/default", handler.runner_default_set)
    server.delete("/api/runners/:id", handler.runner_remove)
    server.put("/api/runners/:id/name", handler.runner_name_set)
    server.put(
        "/api/runners/platform/run-limit", handler.platform_runner_run_limit_set
    )
    server.put(
        "/api/runners/platform/privileged-sandbox",
        handler.platform_runner_privileged_sandbox_set,
    )
    server.put("/api/runners/:id/run-limit", handler.runner_run_limit_set)
    server.put(
        "/api/runners/:id/privileged-sandbox", handler.runner_privileged_sandbox_set
    )
    server.put(
        "/api/runners/:id/shared-projects", handler.runner_shared_projects_set
    )
    server.get("/api/runners/:id/maintenance", handler.runner_maintenance)
    server.post("/api/runners/:id/maintenance", handler.runner_maintenance)
    server.get("/api/runners/:id/workspace-root", handler.runner_workspace_root)
    server.put("/api/runners/:id/workspace-root", handler.runner_workspace_root)
    server.post("/api/runners/:id/models/probe", handler.probe_runner_models)
    server.put("/api/runners/:id/models", handler.save_runner_login_models)
    server.post("/api/runners/heartbeat", handler.runner_heartbeat)
    server.get("/api/runners/tasks", handler.runner_tasks_collection)
    server.post("/api/runners/tasks", handler.runner_tasks_collection)
    server.post("/api/runners/tasks/claim", handler.runner_task_claim)
    server.get("/api/runners/tasks/:id", handler.runner_task_get)
    server.post("/api/runners/tasks/:id/cancel", handler.runner_task_cancel)
    server.post("/api/runners/tasks/:id/start", handler.runner_task_start)
    server.post(
        "/api/runners/tasks/:id/lease/renew", handler.runner_task_lease_renew
    )
    server.get("/api/runners/tasks/:id/events", handler.runner_task_events_out)
    server.post(
        "/api/runners/tasks/:id/events", handler.runner_task_events_ingest
    )
    server.post("/api/runners/tasks/:id/complete", handler.runner_task_complete)
    server.put(
        "/api/runners/tasks/:id/output-file", handler.runner_task_output_file
    )
    server.get(
        "/api/runners/tasks/:id/input-file", handler.runner_task_input_file
    )
    server.get("/api/runners/tasks/:id/control", handler.runner_task_control)
    server.put("/api/runners/runtimes", handler.runner_runtime_status)
    server.post("/api/runners/runtimes", handler.runner_runtime_status)
    server.post("/api/runners/runtimes/test", handler.runner_runtime_test)

    # --- machine plane /runners/* (runner-preview and binary routes live ---
    # --- in runner_preview.py / runner_binary.py) -------------------------
    server.get("/runners/connect", handler.runner_control_connect)
    server.post(
        RUNNER_WORKSPACE_RELAY_PATH,
        handle_runner_workspace_relay(handler.engine, handler.runner_controls),
    )
    server.post("/runners/register", handler.runner_register)
    server.post("/runners/deregister", handler.runner_deregister)
    server.post("/runners/disconnect", handler.runner_disconnect)
    server.post("/runners/heartbeat", handler.runner_heartbeat)
    server.get("/runners/privileged-sandbox", handler.runner_privileged_sandbox_setting)
    server.post("/runners/tasks/claim", handler.runner_task_claim)
    server.post("/runners/tasks/:id/start", handler.runner_task_start)
    server.post("/runners/tasks/:id/lease/renew", handler.runner_task_lease_renew)
    server.post("/runners/tasks/:id/events", handler.runner_task_events_ingest)
    server.post("/runners/tasks/:id/complete", handler.runner_task_complete)
    server.put("/runners/tasks/:id/output-file", handler.runner_task_output_file)
    server.get("/runners/tasks/:id/input-file", handler.runner_task_input_file)
    server.get("/runners/tasks/:id/control", handler.runner_task_control)
    server.put(
        "/runners/previews/:previewId/content", handler.runner_preview_content
    )
    server.post(
        "/runners/previews/:previewId/complete", handler.runner_preview_complete
    )


__all__ = [
    "RunnersHandlers",
    "constantTimeEqual",
    "new_runner_session_token",
    "normalizeRunnerRuntimes",
    "random_id",
    "register_routes",
    "resolveRunnerTaskSandbox",
    "runnerBindCode",
    "runnerBindCodePrefix",
    "runnerBindCodeTTL",
    "runnerBootstrapToken",
    "runnerDBPollDefault",
    "runnerDBPollInterval",
    "runnerLongPollDefault",
    "runnerLongPollTimeout",
    "runnerMaySeeTask",
    "runnerOfflineThreshold",
    "runnerSessionTTL",
    "runnerSessionTokenPrefix",
    "runnerSweepInterval",
    "runnerTaskLeaseTTL",
    "runnerWaiter",
    "runnerWaiterRegistry",
    "runners_handler",
    "startRunnerSweeper",
    "validateRunnerTaskOutputs",
]