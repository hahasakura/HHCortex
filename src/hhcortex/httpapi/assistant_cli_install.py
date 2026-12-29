"""CLI on-demand installation endpoints."""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
import threading
from typing import Any

from . import gin_helpers as gh
from .language import contains_han, request_language

CLI_INSTALL_TIMEOUT_SECONDS = 600.0
CLI_INSTALL_HTTP_FAILURE = re.compile(r"安装脚本下载失败（HTTP ([0-9]+)）")
ASSISTANT_GENERATION_FAILED_MESSAGE = "AI 助手生成失败，请稍后重试"

ENGLISH_CLI_INSTALL_DETAILS: dict[str, str] = {
    "安装脚本下载必须使用 HTTPS": "The installation script must be downloaded over HTTPS",
    "服务器上没有 bash，无法安装": "The server needs bash to install this CLI",
    "服务器上没有 npm，无法安装": "The server needs npm to install this CLI",
    "没有配置 CLI 安装目录": "No CLI installation directory is configured",
    "无法确定安装用户的主目录": "Could not locate the installer user's home directory",
    "准备安装目录失败：": "Could not prepare the installation directory: ",
    "下载官方安装脚本失败：": "Could not download the official installation script: ",
    "安装后没有找到可执行文件 ": "Executable not found after installation: ",
    "启用安装结果失败：": "Could not activate the installation: ",
    "等待安装超时或已取消：": "Waiting for installation timed out or was canceled: ",
    "安装超时或已取消": "Installation timed out or was canceled",
}

_cli_install_jobs_lock = threading.Lock()
_cli_install_jobs: dict[str, dict[str, Any]] = {}

STATUS_MISSING = "missing"
STATUS_INSTALLING = "installing"
STATUS_INSTALLED = "installed"
STATUS_FAILED = "failed"

PHASE_WAITING = "waiting"
PHASE_VERIFYING = "verifying"


def _now() -> dt.datetime:
    return dt.datetime.now(dt.UTC)


def _wire_time(value: dt.datetime | None) -> str:
    if value is None:
        return ""
    value = value.astimezone(dt.UTC)
    text = value.isoformat(timespec="microseconds").replace("+00:00", "Z")
    return text.replace(".000000Z", "Z")


def _localized(state: dict[str, Any], lang: str) -> dict[str, Any]:
    out = dict(state)
    if lang != "en" or not contains_han(str(out.get("error", ""))):
        return out
    message = str(out.get("error", ""))
    if message.startswith("安装 ") and " 失败：" in message[len("安装 ") :]:
        tail = message[len("安装 ") :]
        engine, cause = tail.split(" 失败：", 1)
        message = "Could not install " + engine + ": " + cause
    if message.startswith("安装结束后，会话仍无法找到 "):
        tail = message[len("安装结束后，会话仍无法找到 ") :]
        tail = tail.removesuffix(" 可执行文件")
        message = "The executable is still unavailable after installation: " + tail
    for old in sorted(ENGLISH_CLI_INSTALL_DETAILS, key=len, reverse=True):
        message = message.replace(old, ENGLISH_CLI_INSTALL_DETAILS[old])
    message = CLI_INSTALL_HTTP_FAILURE.sub("Could not download the installation script (HTTP \\1)", message)
    if contains_han(message):
        message = "The CLI could not be installed. Try again or ask your administrator to review the installation log."
    out["error"] = message
    return out


def cli_install_response_to_wire(state: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"engine": state.get("engine", ""), "status": state.get("status", "")}
    error = state.get("error", "")
    if error:
        out["error"] = error
    started = state.get("startedAt")
    if started:
        out["startedAt"] = _wire_time(started) if isinstance(started, dt.datetime) else started
    updated = state.get("updatedAt")
    if updated:
        out["updatedAt"] = _wire_time(updated) if isinstance(updated, dt.datetime) else updated
    phase = state.get("phase", "")
    if phase:
        out["phase"] = phase
    if state.get("downloadedBytes", 0):
        out["downloadedBytes"] = int(state["downloadedBytes"])
    if state.get("totalBytes", 0):
        out["totalBytes"] = int(state["totalBytes"])
    return out


def assistant_install_engine(engine_id: str) -> str:
    value = (engine_id or "").strip()
    if value in ("claude", "claude-code"):
        return "claude-code"
    return value


def _installable(engine: str) -> bool:
    try:
        from hhcortex.runtime import cli_ondemand

        return bool(cli_ondemand.on_demand_installable(engine))
    except Exception:
        return engine in ("codex", "codebuddy", "claude-code", "opencode", "cursor", "agy", "kimi", "pi", "dsh")


def _resolve_bin(engine: str) -> str:
    try:
        from . import assistant_engine_cli

        fn = getattr(assistant_engine_cli, "resolve_assistant_engine_bin", None)
        if callable(fn):
            return str(fn(engine))
    except Exception as exc:
        if type(exc).__name__ == "AssistantCLIMissingError":
            raise
    import shutil

    binary = {"claude-code": "claude", "codex": "codex", "codebuddy": "codebuddy"}.get(engine, engine)
    path = shutil.which(binary)
    if path:
        return path
    try:
        from hhcortex.runtime import cli_ondemand

        found, ok = cli_ondemand.on_demand_cli_path(engine)
        if ok:
            return found
    except Exception:
        pass
    from .assistant_engine_cli import AssistantCLIMissingError

    raise AssistantCLIMissingError(engine, binary)


def assistant_cli_installed_notice(engine: str) -> str:
    try:
        from .feature_model import assistant_engine_label

        label = assistant_engine_label(engine)
    except Exception:
        label = engine
    return label + " 已安装，请重新发送。"


def _require_user_error(request: Any, status: bool = False) -> str:
    lang = request_language(request)
    if lang == "en":
        if status:
            return "Sign in to check CLI installation status."
        return "Sign in to install a CLI."
    return "请先登录后再安装 CLI"


async def _auth_user(handler: Any, request: Any) -> Any:
    from .assistant_preferences import current_user

    return await current_user(handler, request)


def _state_json(engine: str, state: dict[str, Any], lang: str) -> dict[str, Any]:
    return cli_install_response_to_wire(_localized(state, lang))


def _report_progress(job: dict[str, Any], progress: Any) -> None:
    if progress is None:
        return
    phase = getattr(progress, "phase", "") or (progress.get("phase", "") if isinstance(progress, dict) else "")
    downloaded = int(getattr(progress, "downloaded_bytes", 0) or (progress.get("downloadedBytes", 0) if isinstance(progress, dict) else 0) or 0)
    total = int(getattr(progress, "total_bytes", 0) or (progress.get("totalBytes", 0) if isinstance(progress, dict) else 0) or 0)
    with _cli_install_jobs_lock:
        current = (job["state"].get("phase", ""), job["state"].get("downloadedBytes", 0), job["state"].get("totalBytes", 0))
        if current != (phase, downloaded, total):
            job["state"]["phase"] = phase
            job["state"]["downloadedBytes"] = downloaded
            job["state"]["totalBytes"] = total
            job["state"]["updatedAt"] = _now()


async def _run_cli_install(handler: Any, engine: str, job: dict[str, Any]) -> None:
    error: BaseException | None = None
    try:
        from hhcortex.runtime import cli_ondemand

        await cli_ondemand.install_on_demand_cli_with_progress(
            None, engine, lambda progress: _report_progress(job, progress)
        )
        _report_progress(job, {"phase": PHASE_VERIFYING})
        try:
            _resolve_bin(engine)
        except Exception:
            from .feature_model import assistant_engine_label

            error = RuntimeError(
                f"安装结束后，会话仍无法找到 {assistant_engine_label(engine)} 可执行文件"
            )
    except Exception as exc:
        error = exc
    if error is not None:
        logging.getLogger(__name__).warning("assistant CLI install %s: %s", engine, error)
    else:
        if engine == "codebuddy":
            try:
                from .assistant_models import forget_cli_models

                forget_cli_models()
            except Exception:
                pass
        await _note_cli_installed(handler, engine)
    with _cli_install_jobs_lock:
        job["state"]["status"] = STATUS_FAILED if error is not None else STATUS_INSTALLED
        job["state"]["updatedAt"] = _now()
        if error is not None:
            job["state"]["error"] = str(error)
    job["done"].set()


async def _note_cli_installed(handler: Any, engine: str) -> None:
    repo = getattr(handler, "repo", None) or getattr(handler, "store", None)
    if repo is None:
        return
    try:
        from .assistant_engine_cli import AssistantCLIMissingError

        missing = str(AssistantCLIMissingError(engine))
        notice = assistant_cli_installed_notice(engine)
        method = getattr(repo, "replace_installed_cli_failure", None)
        if not callable(method):
            assistant = getattr(repo, "assistant", None)
            method = getattr(assistant, "replace_installed_cli_failure", None)
        if callable(method):
            await gh.await_maybe(method(engine, missing, ASSISTANT_GENERATION_FAILED_MESSAGE, notice))
    except Exception as exc:
        logging.getLogger(__name__).warning("assistant CLI install notice %s: %s", engine, exc)


def start_cli_install(handler: Any, engine: str) -> dict[str, Any] | None:
    with _cli_install_jobs_lock:
        existing = _cli_install_jobs.get(engine)
        if existing is not None and existing["state"].get("status") == STATUS_INSTALLING:
            return existing
    try:
        _resolve_bin(engine)
        return None
    except Exception:
        pass
    now = _now()
    job: dict[str, Any] = {
        "state": {
            "engine": engine,
            "status": STATUS_INSTALLING,
            "startedAt": now,
            "updatedAt": now,
            "phase": PHASE_WAITING,
            "downloadedBytes": 0,
            "totalBytes": 0,
            "error": "",
        },
        "done": asyncio.Event(),
    }
    with _cli_install_jobs_lock:
        existing = _cli_install_jobs.get(engine)
        if existing is not None and existing["state"].get("status") == STATUS_INSTALLING:
            return existing
        _cli_install_jobs[engine] = job
    task = asyncio.get_running_loop().create_task(_run_cli_install(handler, engine, job))
    job["task"] = task
    return job


def cli_install_state(engine: str) -> dict[str, Any]:
    state: dict[str, Any] = {"engine": engine, "status": STATUS_MISSING, "error": ""}
    with _cli_install_jobs_lock:
        job = _cli_install_jobs.get(engine)
        if job is not None:
            state = dict(job["state"])
    if state.get("status") == STATUS_INSTALLING:
        return state
    try:
        _resolve_bin(engine)
    except Exception:
        if state.get("status") == STATUS_FAILED:
            return state
        return {"engine": engine, "status": STATUS_MISSING, "error": ""}
    if state.get("status") == STATUS_INSTALLED:
        return state
    return {"engine": engine, "status": STATUS_INSTALLED, "error": ""}


class AssistantCliInstallMixin:
    """CLI install handler attached to AssistantHandlers."""

    async def install_cli(self, request: Any) -> Any:
        lang = request_language(request)
        user = await _auth_user(self, request)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": _require_user_error(request)}, 401)
        try:
            body = await gh.decode(request)
        except gh.HTTPError as exc:
            return gh.json_response({"error": exc.message}, exc.status)
        data = body if isinstance(body, dict) else {}
        engine = assistant_install_engine(str(data.get("engine", "") or ""))
        if not _installable(engine):
            message = (
                "This CLI cannot be installed from a conversation."
                if lang == "en"
                else "这个 CLI 不能从对话里安装"
            )
            return gh.json_response({"error": message}, 400)
        headers = {"Cache-Control": "private, no-store"}
        job = start_cli_install(self, engine)
        prefer = ""
        try:
            prefer = request.headers.get("prefer", "") or ""
        except Exception:
            prefer = ""
        if prefer.strip().lower() == "respond-async":
            headers["Preference-Applied"] = "respond-async"
            if job is None:
                return gh.json_response(
                    {"engine": engine, "status": STATUS_INSTALLED}, 200, headers=headers
                )
            with _cli_install_jobs_lock:
                state = dict(job["state"])
            return gh.json_response(_state_json(engine, state, lang), 202, headers=headers)
        if job is not None:
            await job["done"].wait()
            with _cli_install_jobs_lock:
                state = dict(job["state"])
            if state.get("error"):
                return gh.json_response({"error": _localized(state, lang).get("error", "")}, 502, headers=headers)
        return gh.json_response({"engine": engine, "installed": True}, 200, headers=headers)

    async def cli_install_status(self, request: Any) -> Any:
        lang = request_language(request)
        user = await _auth_user(self, request)
        if user is None or int(getattr(user, "id", 0) or 0) <= 0:
            return gh.json_response({"error": _require_user_error(request, True)}, 401)
        engine = assistant_install_engine(gh.query(request, "engine"))
        if not _installable(engine) and engine != "zcode":
            message = (
                "This CLI cannot be installed from a conversation."
                if lang == "en"
                else "这个 CLI 不能从对话里安装"
            )
            return gh.json_response({"error": message}, 400)
        state = cli_install_state(engine)
        return gh.json_response(
            _state_json(engine, state, lang), 200, headers={"Cache-Control": "private, no-store"}
        )

    installCLI = install_cli
    cliInstallStatus = cli_install_status


class _RouteProxy:
    def __init__(self, server: Any, method: str) -> None:
        self.server = server
        self.method = method

    def _handler(self) -> Any:
        handler = self.server.handlers.get("assistant")
        if handler is None:
            handler = _StandaloneAssistantHandlers(self.server)
            self.server.handlers["assistant"] = handler
            self.server.assistant = handler
        return handler

    async def __call__(self, request: Any) -> Any:
        return await getattr(self._handler(), self.method)(request)


class _StandaloneAssistantHandlers(AssistantCliInstallMixin):
    def __init__(self, server: Any) -> None:
        self.server = server
        self.repo = getattr(server, "store", None) or getattr(server, "repo", None)
        self.store = self.repo
        self.engine = getattr(server, "engine", None)
        self.notifications = getattr(server, "notifications", None)


def register_routes(server: Any) -> None:
    server.add_route("POST", "/api/assistant/cli-install", _RouteProxy(server, "install_cli"))
    server.add_route("GET", "/api/assistant/cli-install", _RouteProxy(server, "cli_install_status"))


__all__ = [
    "ASSISTANT_GENERATION_FAILED_MESSAGE",
    "CLI_INSTALL_TIMEOUT_SECONDS",
    "AssistantCliInstallMixin",
    "assistant_cli_installed_notice",
    "assistant_install_engine",
    "cli_install_response_to_wire",
    "cli_install_state",
    "register_routes",
    "start_cli_install",
]