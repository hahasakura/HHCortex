"""Task panel HTTP API for a run's agent browser.

Browser operations travel to the executor
hosting the run workspace (local engine, remote host or CLI runner) through
the engine's browser operation channel.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import threading
import time
from typing import Any

from starlette.requests import Request
from starlette.responses import Response

from hhcortex.httpapi import auth_context as ac
from hhcortex.httpapi import gin_helpers as gh
from hhcortex.httpapi.server import HandlerBase

from .browser_devserver import BrowserDevServerMixin
from .browser_stream import BrowserStreamMixin

logger = logging.getLogger(__name__)

BROWSER_READ_OPERATIONS = frozenset({"", "status", "frame"})
BROWSER_TOUCH_INTERVAL = 60.0
RUNNER_PREVIEW_BUSY_CODE = "preview_busy"
DEV_SERVER_TIMEOUT = 90.0


async def _maybe_call(obj: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        method = getattr(obj, name, None)
        if callable(method):
            try:
                return await gh.await_maybe(method(*args))
            except TypeError:
                continue
    return default


def _repo_of(obj: Any) -> Any:
    if obj is None:
        return None
    return getattr(obj, "repo", None) or getattr(obj, "store", None) or obj


async def repo_run_state(handler_or_repo: Any, run_id: str) -> Any:
    repo = _repo_of(handler_or_repo)
    if repo is None:
        return None
    for target in (getattr(repo, "runs", None), repo):
        if target is None:
            continue
        value = await _maybe_call(target, ("run_state", "RunState"), run_id, default=None)
        if value is not None:
            return value
    return None


async def repo_run_header(handler_or_repo: Any, run_id: str) -> Any:
    repo = _repo_of(handler_or_repo)
    if repo is None:
        return None
    for target in (getattr(repo, "runs", None), repo):
        if target is None:
            continue
        value = await _maybe_call(target, ("run_header", "RunHeader"), run_id, default=None)
        if value is not None:
            return value
    return None


async def repo_project(handler_or_repo: Any, project_id: str) -> Any:
    repo = _repo_of(handler_or_repo)
    if repo is None or not project_id:
        return None
    for target in (getattr(repo, "projects", None), repo):
        if target is None:
            continue
        value = await _maybe_call(target, ("project", "Project"), project_id, default=None)
        if value is not None:
            return value
    return None


async def repo_touch_workspace(handler_or_repo: Any, run_id: str, now: dt.datetime) -> None:
    repo = _repo_of(handler_or_repo)
    if repo is None:
        return
    for target in (getattr(repo, "workspace_checkpoints", None), getattr(repo, "runs", None), repo):
        if target is None:
            continue
        method = getattr(target, "touch_workspace_use", None) or getattr(target, "TouchWorkspaceUse", None)
        if callable(method):
            try:
                value = method(run_id, now)
                await gh.await_maybe(value)
            except Exception:
                pass
            return


def run_is_personal_workspace(run: Any) -> bool:
    try:
        from hhcortex.domain.run import run_is_personal_workspace as _personal

        return bool(_personal(run))
    except Exception:
        ctx = getattr(run, "execution_context", None)
        return getattr(run, "kind", "") == "workspace" and not (getattr(ctx, "project_id", "") or "")


def run_project_id(run: Any) -> str:
    ctx = getattr(run, "execution_context", None)
    return (getattr(ctx, "project_id", "") or "").strip()


def project_allows_control(project: Any, user_id: int) -> bool:
    if project is None:
        return False
    members = getattr(project, "members", None) or []
    owner_id = int(getattr(project, "owner_id", 0) or 0)
    if owner_id == user_id or (owner_id == 0 and len(members) == 0):
        return True
    for member in members:
        if int(getattr(member, "user_id", 0) or 0) == user_id:
            role = (getattr(member, "role", "") or "").strip().lower()
            if role != "viewer":
                return True
    return False


async def engine_attr(handler: Any, names: tuple[str, ...], *args: Any, default: Any = None) -> Any:
    engine = getattr(handler, "engine", None)
    if engine is None:
        return default
    return await _maybe_call(engine, names, *args, default=default)


async def first_non_empty(*values: Any) -> str:
    for value in values:
        text = str(value or "")
        if text.strip():
            return text
    return ""


class BrowserHandlers(BrowserDevServerMixin, BrowserStreamMixin, HandlerBase):
    """browserHandlers: panel browser control, dev preview and frame stream."""

    def __init__(self, server: Any, **deps: Any) -> None:
        super().__init__(server, **deps)
        self.runner_controls = deps.get("runner_controls", getattr(server, "runner_controls", None))
        self._touch_lock = threading.Lock()
        self._touched: dict[str, float] = {}

    # -- repo helpers exposed to mixins -------------------------------------

    async def repo_run_state(self, run_id: str) -> Any:
        return await repo_run_state(self, run_id)

    async def repo_project(self, project_id: str) -> Any:
        return await repo_project(self, project_id)

    # -- request user --------------------------------------------------------

    async def request_user(self, request: Request, allow_bearer: bool = True) -> Any:
        return await ac.request_user(request, allow_bearer, self.server)

    async def login_disabled(self, login: str) -> bool:
        if not (login or "").strip():
            return False
        repo = _repo_of(self)
        if repo is None:
            return False
        user = await _maybe_call(
            getattr(repo, "users", None),
            ("user_by_login_name", "UserByLoginName"),
            login,
            default=None,
        )
        if user is None:
            user = await _maybe_call(repo, ("user_by_login_name", "UserByLoginName"), login, default=None)
        if user is None:
            return False
        disabled = getattr(user, "disabled", None)
        if callable(disabled):
            try:
                return bool(disabled())
            except Exception:
                return False
        return bool(getattr(user, "disabled", False))

    # -- control permission and workspace touch ------------------------------

    async def can_control(self, request: Request, run: Any, user_id: int) -> bool:
        if run_is_personal_workspace(run):
            ctx = getattr(run, "execution_context", None)
            return user_id > 0 and user_id == int(getattr(ctx, "responsible_user_id", 0) or 0)
        main_bot_run = getattr(getattr(request, "state", None), "main_bot_workspace_run", "")
        if main_bot_run and main_bot_run == getattr(run, "id", ""):
            return True
        try:
            if await ac.is_platform_admin(request, self.server):
                return True
        except Exception:
            pass
        project = await self.repo_project(run_project_id(run))
        if project is None:
            return False
        return project_allows_control(project, user_id)

    def touch_workspace(self, run_id: str) -> None:
        now = time.monotonic()
        with self._touch_lock:
            last = self._touched.get(run_id)
            if last is not None and now - last < BROWSER_TOUCH_INTERVAL:
                return
            cutoff = now - BROWSER_TOUCH_INTERVAL
            for ident in list(self._touched):
                if self._touched[ident] < cutoff:
                    del self._touched[ident]
            self._touched[run_id] = now
        asyncio.get_event_loop().create_task(
            repo_touch_workspace(self, run_id, dt.datetime.now(dt.UTC))
        )

    # -- browser route -------------------------------------------------------

    async def browser(self, request: Request) -> Response:
        run_id = (request.path_params.get("id") or "").strip()
        run = await self.repo_run_state(run_id)
        if run is None:
            return gh.json_response({"error": "运行不存在"}, 404)
        user = await self.request_user(request, True)
        if user is None:
            return gh.json_response({"error": "请先登录"}, 401)
        raw = await request.body()
        if len(raw) > 256 << 10:
            return gh.respond(gh.HTTPError(413, gh.BODY_TOO_LARGE_MESSAGE))
        try:
            payload = gh.parse_json(raw) if raw.strip() else {}
            if not isinstance(payload, dict):
                raise gh.HTTPError(400, "invalid request body")
            req = self._browser_request(payload)
        except gh.HTTPError as exc:
            return gh.respond(exc)
        except Exception as exc:
            return gh.respond(exc)
        operation = str(getattr(req, "operation", "") or "")
        user_id = int(getattr(user, "id", 0) or 0)
        if operation not in BROWSER_READ_OPERATIONS and not await self.can_control(request, run, user_id):
            return gh.json_response({"error": "无权操作该任务的浏览器"}, 403)
        if operation not in BROWSER_READ_OPERATIONS:
            self.touch_workspace(getattr(run, "id", run_id))
        payload_bytes, op_err = await self.dispatch(request, run, req)
        if op_err:
            state = self._decode_state(payload_bytes)
            return gh.json_response({"error": op_err, "state": state}, 409)
        content = payload_bytes if isinstance(payload_bytes, (bytes, bytearray)) else gh.go_json_marshal(payload_bytes).encode()
        return Response(content=bytes(content), status_code=200, headers={"content-type": "application/json; charset=utf-8"})

    def _browser_request(self, payload: dict[str, Any]) -> Any:
        try:
            from hhcortex.domain.models import BrowserRequest

            return BrowserRequest.from_wire(payload)
        except Exception:

            class _Req:
                def __init__(self, data: dict[str, Any]) -> None:
                    self.operation = str(data.get("operation") or "")
                    self.ensure = bool(data.get("ensure") or False)
                    self.after = int(data.get("after") or 0)
                    self.wait_ms = int(data.get("waitMs") or 0)
                    self.events = list(data.get("events") or [])
                    self.http = data.get("http")
                    self.file = str(data.get("file") or "")
                    self.url = str(data.get("url") or "")
                    self.raw = data

            return _Req(payload)

    @staticmethod
    def _decode_state(payload: Any) -> dict[str, Any]:
        if isinstance(payload, dict):
            return payload
        if isinstance(payload, (bytes, bytearray)):
            try:
                decoded = json.loads(bytes(payload).decode("utf-8", errors="replace"))
                return decoded if isinstance(decoded, dict) else {}
            except ValueError:
                return {}
        if isinstance(payload, str):
            try:
                decoded = json.loads(payload)
                return decoded if isinstance(decoded, dict) else {}
            except ValueError:
                return {}
        return {}

    def browser_request_timeout(self, req: Any) -> float:
        if bool(getattr(req, "ensure", False)):
            return 240.0
        operation = str(getattr(req, "operation", "") or "")
        if operation in ("http", "file"):
            return DEV_SERVER_TIMEOUT
        return 15.0

    async def dispatch(self, ctx: Any, run: Any, req: Any) -> tuple[bytes | dict[str, Any], str]:
        """Reach the browser wherever the run workspace lives."""
        timeout = self.browser_request_timeout(req)
        try:
            return await asyncio.wait_for(self._dispatch_inner(ctx, run, req), timeout=timeout)
        except TimeoutError:
            return browser_reason("浏览器请求超时"), ""

    async def _dispatch_inner(self, ctx: Any, run: Any, req: Any) -> tuple[bytes | dict[str, Any], str]:
        response: Any = None
        err: BaseException | None = None
        runner_id = await engine_attr(
            self,
            ("run_execution_runner", "RunExecutionRunner", "default_execution_runner"),
            run,
            default="",
        )
        remote_host = bool(
            await engine_attr(self, ("workspace_remote_host", "WorkspaceRemoteHost"), run, default=False)
        )
        if runner_id:
            controls = self.runner_controls
            if controls is None:
                return browser_reason("执行端未连接"), ""
            try:
                request = await engine_attr(
                    self, ("browser_workspace_request", "BrowserWorkspaceRequest"), run, req
                )
            except Exception as exc:
                return browser_reason(str(exc)), ""
            try:
                response = await _maybe_call(
                    controls,
                    ("request_workspace", "requestWorkspace"),
                    ctx,
                    runner_id,
                    request,
                )
            except Exception as exc:
                err = exc
        elif remote_host:
            try:
                response = await engine_attr(
                    self,
                    ("forward_browser_request", "ForwardBrowserRequest"),
                    ctx,
                    run,
                    req,
                )
            except Exception as exc:
                err = exc
        else:
            try:
                response = await engine_attr(
                    self,
                    ("handle_browser_request", "HandleBrowserRequest"),
                    ctx,
                    run,
                    req,
                )
            except Exception as exc:
                err = exc

        response = _response_value(response)
        code = str(_rget(response, "code", "") or "")
        error = str(_rget(response, "error", "") or "")
        payload = _rget(response, "payload", None)
        if code == RUNNER_PREVIEW_BUSY_CODE:
            return browser_reason(error), error
        if err is not None:
            return browser_reason("浏览器所在执行端不可达：" + str(err)), ""
        if not payload:
            reason = error.strip()
            if not reason or "unsupported operation" in reason or "not a directory" in reason:
                reason = "执行端版本过旧，暂不支持 Agent 浏览器"
            return browser_reason(reason), ""
        if isinstance(payload, (bytes, bytearray)):
            return bytes(payload), error
        if isinstance(payload, str):
            return payload.encode("utf-8"), error
        return gh.go_json_marshal(payload).encode("utf-8"), error


def _response_value(response: Any) -> Any:
    if isinstance(response, tuple) and len(response) == 2:
        return response[0]
    return response


def _rget(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        if name in obj:
            return obj[name]
        for key in (name.replace("_", ""), name[:1].upper() + name[1:]):
            if key in obj:
                return obj[key]
        return default
    return getattr(obj, name, default)


def browser_reason(reason: str) -> bytes:
    return gh.go_json_marshal({"available": False, "reason": reason, "seq": 0}).encode("utf-8")


def register_routes(server: Any) -> BrowserHandlers:
    existing = server.handlers.get("browser")
    if existing is None:
        existing = getattr(server, "browser", None)
    if existing is None:
        existing = BrowserHandlers(server)
    server.handlers["browser"] = existing
    try:
        server.browser = existing
    except Exception:
        pass
    if getattr(server, "browser_devserver_middleware", None) is None:
        try:
            server.browser_devserver_middleware = existing.dev_server_host()
        except Exception:
            pass
    if not getattr(server, "_browser_routes_registered", False):
        server.post("/api/runs/:id/browser", existing.browser)
        server.get("/api/runs/:id/browser/stream", existing.stream)
        server.any("/devpreview/*path", existing.devpreview_route)
        try:
            server._browser_routes_registered = True
        except Exception:
            pass
    return existing


def browser_handler(server: Any) -> BrowserHandlers:
    return register_routes(server)


BrowserRequestTimeout = BrowserHandlers.browser_request_timeout
browserReadOperations = BROWSER_READ_OPERATIONS
browserTouchInterval = BROWSER_TOUCH_INTERVAL

__all__ = [
    "BROWSER_READ_OPERATIONS",
    "BROWSER_TOUCH_INTERVAL",
    "BrowserHandlers",
    "BrowserRequestTimeout",
    "browserReadOperations",
    "browserTouchInterval",
    "browser_handler",
    "browser_reason",
    "project_allows_control",
    "register_routes",
    "repo_project",
    "repo_run_header",
    "repo_run_state",
    "repo_touch_workspace",
    "run_is_personal_workspace",
    "run_project_id",
]