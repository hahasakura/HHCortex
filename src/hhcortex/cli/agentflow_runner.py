"""agentflow-runner: HHCortex CLI runner daemon entry point.

The runner daemon is not part of this module yet; it assembles the runner configuration from flags and environment, resolves the daemon lazily, and supports injected ``daemon_factory``/``exec_hook`` hooks so the entry point stays testable.
"""

from __future__ import annotations

import inspect
import os
import re
import signal as signal_module
import sys
import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Self

from . import agentflow as _agentflow
from .agentflow import (
    FlagHelp,
    FlagParseError,
    FlagSet,
    _call_async,
    _exit_code,
    apply_dotenv_text,
    log_fatal,
    log_line,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_CONCURRENCY = 1
DEFAULT_HEARTBEAT_SECONDS = 30.0
DEFAULT_LONG_POLL_SECONDS = 35.0

DEFAULT_HEARTBEAT = DEFAULT_HEARTBEAT_SECONDS
DEFAULT_LONG_POLL = DEFAULT_LONG_POLL_SECONDS

defaultHeartbeat = DEFAULT_HEARTBEAT_SECONDS
defaultLongPoll = DEFAULT_LONG_POLL_SECONDS

ENV_SERVER_URL = "AGENTFLOW_SERVER_URL"
ENV_BOOTSTRAP_TOKEN = "AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN"
ENV_STATE_PATH = "AGENTFLOW_RUNNER_STATE_PATH"
ENV_NAME = "AGENTFLOW_RUNNER_NAME"
ENV_WORKSPACE = "AGENTFLOW_RUNNER_WORKSPACE"
ENV_CONCURRENCY = "AGENTFLOW_RUNNER_CONCURRENCY"
ENV_MANAGED_CLI_ROOT = "AGENTFLOW_MANAGED_CLI_ROOT"

# ---------------------------------------------------------------------------
# Injectable hooks (None means use the default implementation)
# ---------------------------------------------------------------------------

daemon_factory: Callable[[RunnerConfig], Any] | None = None
exec_hook: Callable[[str, list[str], Mapping[str, str]], Any] | None = None
locate_hook: Callable[[], str] | None = None

# --- Pure helpers ---


def _trim_space(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def concurrency_from_env(fallback: int, env: Mapping[str, str] | None = None) -> int:
    """Return AGENTFLOW_RUNNER_CONCURRENCY when it is a positive integer."""
    environ = os.environ if env is None else env
    raw = _trim_space(environ.get(ENV_CONCURRENCY, ""))
    if raw != "" and re.fullmatch(r"[+-]?[0-9]+", raw):
        try:
            parsed = int(raw, 10)
        except ValueError:
            return fallback
        if parsed > 0 and parsed <= (1 << 63) - 1:
            return parsed
    return fallback


concurrencyFromEnv = concurrency_from_env


def parse_labels(raw: str) -> list[str] | None:
    """Split comma-separated labels, trimming blanks and dropping empties."""
    labels: list[str] = []
    for label in (raw or "").split(","):
        trimmed = label.strip()
        if trimmed != "":
            labels.append(trimmed)
    return labels if labels else None


parseLabels = parse_labels


def first_non_empty(*values: Any) -> str:
    for value in values:
        if value is None:
            continue
        trimmed = str(value).strip()
        if trimmed != "":
            return trimmed
    return ""


firstNonEmpty = first_non_empty


def load_dotenv(path: str | os.PathLike[str] | None = None) -> None:
    """Load KEY=VALUE pairs from .env in the current working directory."""
    target = Path(".env") if path is None else Path(path)
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return
    apply_dotenv_text(text)


loadDotEnv = load_dotenv


# ---------------------------------------------------------------------------
# Flags
# ---------------------------------------------------------------------------


@dataclass
class RunnerOptions:
    server: str = ""
    token: str = ""
    name: str = ""
    state: str = ""
    workspace: str = ""
    concurrency: int = DEFAULT_CONCURRENCY
    heartbeat: float = DEFAULT_HEARTBEAT_SECONDS
    long_poll: float = DEFAULT_LONG_POLL_SECONDS
    auto_update: bool = True
    labels: str = ""
    reuse_run_sandbox: bool = True
    args: list[str] = field(default_factory=list)

    @property
    def statePath(self) -> str:
        return self.state

    @property
    def longPoll(self) -> float:
        return self.long_poll

    @property
    def autoUpdate(self) -> bool:
        return self.auto_update

    @property
    def reuseSandbox(self) -> bool:
        return self.reuse_run_sandbox

    @property
    def state_path(self) -> str:
        return self.state

    @property
    def long_poll_timeout(self) -> float:
        return self.long_poll

    @property
    def auto_update_enabled(self) -> bool:
        return self.auto_update

    @property
    def reuse_sandbox(self) -> bool:
        return self.reuse_run_sandbox


def runner_flagset(program: str = "agentflow-runner") -> FlagSet:
    fs = FlagSet(program)
    fs.string(
        "server",
        "",
        "HHCortex server URL, e.g. https://workflow.example.com (or AGENTFLOW_SERVER_URL)",
    )
    fs.string("token", "", "runner bootstrap token (or AGENTFLOW_RUNNER_BOOTSTRAP_TOKEN)")
    fs.string("name", "", "runner display name (default: hostname)")
    fs.string("state", "", "state file path (default: ~/.agentflow-runner/state.json)")
    fs.string(
        "workspace",
        "",
        "workspace root (defaults to AGENTFLOW_RUNNER_WORKSPACE or ~/.agentflow-runner/workspace)",
    )
    fs.int(
        "concurrency",
        DEFAULT_CONCURRENCY,
        "fallback task concurrency for platform runners and servers without a personal machine limit",
    )
    fs.duration("heartbeat", DEFAULT_HEARTBEAT_SECONDS, "heartbeat interval")
    fs.duration("long-poll", DEFAULT_LONG_POLL_SECONDS, "client-side long-poll timeout; must exceed the server's")
    fs.boolean("auto-update", True, "check for platform updates before claiming queued work")
    fs.string("labels", "", "comma-separated runner labels")
    fs.boolean(
        "reuse-run-sandbox",
        True,
        "run all nodes of a run in one sandbox per definition instead of one per task",
    )
    return fs


def parse_flags(argv: list[str], program: str = "agentflow-runner") -> RunnerOptions:
    parsed = runner_flagset(program).parse(argv)
    values = parsed.values
    return RunnerOptions(
        server=values["server"],
        token=values["token"],
        name=values["name"],
        state=values["state"],
        workspace=values["workspace"],
        concurrency=values["concurrency"],
        heartbeat=values["heartbeat"],
        long_poll=values["long-poll"],
        auto_update=values["auto-update"],
        labels=values["labels"],
        reuse_run_sandbox=values["reuse-run-sandbox"],
        args=list(parsed.positionals),
    )


parseFlags = parse_flags


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class RunnerConfig:
    server_url: str = ""
    bootstrap_token: str = ""
    state_path: str = ""
    name: str = ""
    default_workspace_root: str = ""
    max_concurrency: int = DEFAULT_CONCURRENCY
    heartbeat_interval: float = DEFAULT_HEARTBEAT_SECONDS
    long_poll_timeout: float = DEFAULT_LONG_POLL_SECONDS
    disable_auto_update: bool = False
    managed_cli_root: str = ""
    disable_run_sandbox_reuse: bool = False
    labels: list[str] | None = None
    extra_binaries: dict[str, str] | None = None

    @property
    def ServerURL(self) -> str:
        return self.server_url

    @ServerURL.setter
    def ServerURL(self, value: str) -> None:
        self.server_url = value

    @property
    def BootstrapToken(self) -> str:
        return self.bootstrap_token

    @BootstrapToken.setter
    def BootstrapToken(self, value: str) -> None:
        self.bootstrap_token = value

    @property
    def StatePath(self) -> str:
        return self.state_path

    @StatePath.setter
    def StatePath(self, value: str) -> None:
        self.state_path = value

    @property
    def Name(self) -> str:
        return self.name

    @Name.setter
    def Name(self, value: str) -> None:
        self.name = value

    @property
    def DefaultWorkspaceRoot(self) -> str:
        return self.default_workspace_root

    @DefaultWorkspaceRoot.setter
    def DefaultWorkspaceRoot(self, value: str) -> None:
        self.default_workspace_root = value

    @property
    def MaxConcurrency(self) -> int:
        return self.max_concurrency

    @MaxConcurrency.setter
    def MaxConcurrency(self, value: int) -> None:
        self.max_concurrency = value

    @property
    def HeartbeatInterval(self) -> float:
        return self.heartbeat_interval

    @HeartbeatInterval.setter
    def HeartbeatInterval(self, value: float) -> None:
        self.heartbeat_interval = value

    @property
    def LongPollTimeout(self) -> float:
        return self.long_poll_timeout

    @LongPollTimeout.setter
    def LongPollTimeout(self, value: float) -> None:
        self.long_poll_timeout = value

    @property
    def DisableAutoUpdate(self) -> bool:
        return self.disable_auto_update

    @DisableAutoUpdate.setter
    def DisableAutoUpdate(self, value: bool) -> None:
        self.disable_auto_update = value

    @property
    def ManagedCLIRoot(self) -> str:
        return self.managed_cli_root

    @ManagedCLIRoot.setter
    def ManagedCLIRoot(self, value: str) -> None:
        self.managed_cli_root = value

    @property
    def DisableRunSandboxReuse(self) -> bool:
        return self.disable_run_sandbox_reuse

    @DisableRunSandboxReuse.setter
    def DisableRunSandboxReuse(self, value: bool) -> None:
        self.disable_run_sandbox_reuse = value

    @property
    def Labels(self) -> list[str] | None:
        return self.labels

    @Labels.setter
    def Labels(self, value: list[str] | None) -> None:
        self.labels = value

    @property
    def ExtraBinaries(self) -> dict[str, str] | None:
        return self.extra_binaries

    @ExtraBinaries.setter
    def ExtraBinaries(self, value: dict[str, str] | None) -> None:
        self.extra_binaries = value


def config_from_options(options: RunnerOptions, env: Mapping[str, str] | None = None) -> RunnerConfig:
    """Assemble runner.Config from parsed flags and the environment."""
    environ = os.environ if env is None else env
    workspace_root = _trim_space(environ.get(ENV_WORKSPACE, ""))
    if _trim_space(options.workspace) != "":
        workspace_root = options.workspace
    concurrency = concurrency_from_env(options.concurrency, environ)
    return RunnerConfig(
        server_url=first_non_empty(options.server, environ.get(ENV_SERVER_URL, "")),
        bootstrap_token=first_non_empty(options.token, environ.get(ENV_BOOTSTRAP_TOKEN, "")),
        state_path=first_non_empty(options.state, environ.get(ENV_STATE_PATH, "")),
        name=first_non_empty(options.name, environ.get(ENV_NAME, "")),
        default_workspace_root=workspace_root,
        max_concurrency=concurrency,
        heartbeat_interval=float(options.heartbeat),
        long_poll_timeout=float(options.long_poll),
        disable_auto_update=not options.auto_update,
        managed_cli_root=_trim_space(environ.get(ENV_MANAGED_CLI_ROOT, "")),
        disable_run_sandbox_reuse=not options.reuse_run_sandbox,
        labels=parse_labels(options.labels),
    )


build_runner_config = config_from_options
runnerConfigFromOptions = config_from_options


def _trim_trailing_slashes(value: str) -> str:
    text = value or ""
    while text.endswith("/"):
        text = text[:-1]
    return text


def normalize_config(cfg: RunnerConfig) -> RunnerConfig:
    """Apply runner.New's normalization (does not touch the filesystem)."""
    cfg.managed_cli_root = _trim_space(cfg.managed_cli_root)
    cfg.server_url = _trim_trailing_slashes(cfg.server_url)
    if cfg.server_url == "":
        raise ValueError("server URL is required")
    if cfg.state_path == "":
        try:
            home = os.path.expanduser("~")
        except Exception as err:
            raise ValueError(f"resolve default runner state path: {err}") from err
        cfg.state_path = os.path.join(home, ".agentflow-runner", "state.json")
    cfg.max_concurrency = max(cfg.max_concurrency, 1)
    cfg.max_concurrency = min(cfg.max_concurrency, 32)
    if cfg.heartbeat_interval <= 0:
        cfg.heartbeat_interval = DEFAULT_HEARTBEAT_SECONDS
    if cfg.long_poll_timeout <= 0:
        cfg.long_poll_timeout = DEFAULT_LONG_POLL_SECONDS
    if cfg.default_workspace_root == "":
        try:
            home = os.path.expanduser("~")
        except Exception:
            home = ""
        cfg.default_workspace_root = os.path.join(home, ".agentflow-runner", "workspace")
    if cfg.name == "":
        try:
            import socket

            cfg.name = socket.gethostname()
        except OSError:
            cfg.name = ""
    return cfg


normalizeConfig = normalize_config


# ---------------------------------------------------------------------------
# Runner version and daemon resolution
# ---------------------------------------------------------------------------


def runner_version() -> str:
    try:
        from hhcortex.domain import constants

        value = getattr(constants, "RunnerVersionRunLimitConcurrency", "")
        if isinstance(value, str) and value:
            return value
    except ImportError:
        pass
    try:
        from hhcortex.runner import version as version_module  # type: ignore[attr-defined]

        value = getattr(version_module, "VERSION", "") or getattr(version_module, "version", "")
        if callable(value):
            value = value()
        if isinstance(value, str) and value:
            return value
    except Exception:
        pass
    try:
        import hhcortex.runner as runner_module

        for name in ("Version", "version", "VERSION", "__version__"):
            value = getattr(runner_module, name, None)
            if callable(value):
                value = value()
            if isinstance(value, str) and value:
                return value
    except Exception:
        pass
    return "dev"


Version = runner_version
version = runner_version


def resolve_daemon_factory() -> Callable[[RunnerConfig], Any]:
    override = globals().get("daemon_factory")
    if callable(override):
        return override
    try:
        import hhcortex.runner as runner_module
    except ImportError as exc:  # pragma: no cover - package namespace exists
        raise NotImplementedError(
            "runner daemon is not available in this Python port; inject agentflow_runner.daemon_factory"
        ) from exc
    for name in ("New", "new", "NewDaemon", "new_daemon", "create_daemon", "Daemon", "RunnerDaemon"):
        factory = getattr(runner_module, name, None)
        if callable(factory):
            return factory
    raise NotImplementedError(
        "runner daemon is not available in this Python port; "
        "inject agentflow_runner.daemon_factory or provide hhcortex.runner.New"
    )


def create_daemon(cfg: RunnerConfig, *, factory: Callable[[RunnerConfig], Any] | None = None) -> Any:
    creator = factory or resolve_daemon_factory()
    return creator(cfg)


new_daemon = create_daemon


# ---------------------------------------------------------------------------
# Update restart helpers
# ---------------------------------------------------------------------------


def update_ready_error() -> Any:
    try:
        from hhcortex.runner import update as update_module

        return getattr(update_module, "ERR_UPDATE_READY", "runner update ready")
    except ImportError:  # pragma: no cover
        return "runner update ready"


def is_update_ready(err: Any) -> bool:
    if err is None:
        return False
    ready = update_ready_error()
    current: Any = err
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if current is ready:
            return True
        try:
            if current == ready:
                return True
        except Exception:
            pass
        if str(current) == str(ready) or str(current).strip() == str(ready).strip():
            return True
        type_name = type(current).__name__
        if type_name in ("ErrUpdateReady", "UpdateReady", "UpdateReadyError", "RunnerUpdateReady"):
            return True
        for attr in ("code", "err", "reason"):
            try:
                if getattr(current, attr, None) == ready:
                    return True
            except Exception:
                pass
        current = getattr(current, "__cause__", None) or getattr(current, "__context__", None)
    return False


isUpdateReady = is_update_ready


def locate_executable() -> str:
    hook = globals().get("locate_hook")
    if callable(hook):
        return hook()
    try:
        from hhcortex.runner import update as update_module

        current = getattr(update_module, "current_runner_executable", None)
        if callable(current):
            return current()
    except Exception:
        pass
    binary = sys.executable or (sys.argv[0] if sys.argv else "")
    if not binary:
        raise FileNotFoundError("unable to locate runner executable")
    return os.path.realpath(binary)


locate_runner_executable = locate_executable


def syscall_exec(binary: str, argv: list[str], env: Mapping[str, str] | None = None) -> None:
    """Replace the current process (ports syscall.Exec)."""
    os.execve(binary, list(argv), dict(os.environ if env is None else env))


def restart_runner(binary: str, argv: list[str], env: Mapping[str, str]) -> None:
    hook = globals().get("exec_hook")
    if callable(hook):
        hook(binary, list(argv), env)
        return
    syscall_exec(binary, argv, env)


restartRunner = restart_runner
newRunner = create_daemon


# ---------------------------------------------------------------------------
# Signal context and daemon execution
# ---------------------------------------------------------------------------


class RunnerSignalContext(_agentflow.CancelContext):
    """Context cancelled by SIGINT/SIGTERM (ports signal.NotifyContext)."""

    def __init__(self) -> None:
        super().__init__()
        self._previous: dict[int, Any] = {}

    def install(self) -> None:
        if threading.current_thread() is not threading.main_thread():
            return
        for signame in ("SIGINT", "SIGTERM"):
            signum = getattr(signal_module, signame, None)
            if signum is None:
                continue
            try:
                self._previous[signum] = signal_module.getsignal(signum)
                signal_module.signal(signum, lambda _signum, _frame: self.cancel())
            except (ValueError, OSError):
                continue

    def restore(self) -> None:
        for signum, handler in self._previous.items():
            try:
                signal_module.signal(signum, handler)
            except (ValueError, OSError):
                pass
        self._previous.clear()

    def stop(self) -> None:
        self.cancel()
        self.restore()

    def __enter__(self) -> Self:
        self.install()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.restore()


def notify_context() -> RunnerSignalContext:
    ctx = RunnerSignalContext()
    ctx.install()
    return ctx


runnerVersion = runner_version


def _invoke_daemon_run(daemon: Any, ctx: Any) -> Any:
    method = getattr(daemon, "run", None)
    if not callable(method):
        method = getattr(daemon, "Run", None)
    if not callable(method):
        raise TypeError(f"{type(daemon).__name__} has no Run method")
    result = method(ctx)
    if inspect.isawaitable(result):
        result = _agentflow._run_coroutine(result)
    if isinstance(result, BaseException):
        raise result
    if isinstance(result, str) and result != "":
        raise RuntimeError(result)
    return result


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _dispatch_helpers(args: list[str]) -> int | None:
    try:
        if _call_async(_agentflow.run_mcp_call_cli, list(args)):
            return 0
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(err)
        return 1
    try:
        code = _agentflow.run_git_helper_cli(list(args))
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(err)
        return 1
    if code is not None:
        return int(code)
    return None


def _restart_after_update(argv: list[str]) -> int:
    try:
        binary = locate_executable()
    except Exception as err:
        log_fatal(f"locate updated runner: {err}")
        return 1
    log_line("restarting updated runner")
    try:
        restart_runner(binary, argv, dict(os.environ))
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(f"restart updated runner: {err}")
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    full_argv = [sys.argv[0] if sys.argv else "agentflow-runner", *args]

    helper_code = _dispatch_helpers(args)
    if helper_code is not None:
        return helper_code

    try:
        options = parse_flags(args)
    except FlagHelp:
        print(runner_flagset().usage_text(), file=sys.stderr, end="")
        return 0
    except FlagParseError as err:
        print(str(err), file=sys.stderr)
        print(runner_flagset().usage_text(), file=sys.stderr, end="")
        return 2

    load_dotenv()
    cfg = config_from_options(options)
    try:
        cfg = normalize_config(cfg)
    except Exception as err:
        log_fatal(err)
        return 1

    try:
        daemon = create_daemon(cfg)
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(err)
        return 1

    log_line(f"agentflow-runner {runner_version()} connecting to {cfg.server_url}")

    ctx = notify_context()
    err: BaseException | None = None
    try:
        try:
            _invoke_daemon_run(daemon, ctx)
        except SystemExit as exc:
            return _exit_code(exc.code)
        except Exception as exc:
            err = exc
    finally:
        ctx.stop()

    if is_update_ready(err):
        return _restart_after_update(full_argv)
    if err is not None:
        log_fatal(err)
        return 1
    log_line("runner stopped")
    return 0


__all__ = [
    "DEFAULT_CONCURRENCY",
    "DEFAULT_HEARTBEAT",
    "DEFAULT_HEARTBEAT_SECONDS",
    "DEFAULT_LONG_POLL",
    "DEFAULT_LONG_POLL_SECONDS",
    "ENV_BOOTSTRAP_TOKEN",
    "ENV_CONCURRENCY",
    "ENV_MANAGED_CLI_ROOT",
    "ENV_NAME",
    "ENV_SERVER_URL",
    "ENV_STATE_PATH",
    "ENV_WORKSPACE",
    "RunnerConfig",
    "RunnerOptions",
    "RunnerSignalContext",
    "Version",
    "build_runner_config",
    "concurrencyFromEnv",
    "concurrency_from_env",
    "config_from_options",
    "create_daemon",
    "daemon_factory",
    "exec_hook",
    "firstNonEmpty",
    "first_non_empty",
    "isUpdateReady",
    "is_update_ready",
    "loadDotEnv",
    "load_dotenv",
    "locate_executable",
    "locate_hook",
    "locate_runner_executable",
    "main",
    "newRunner",
    "new_daemon",
    "normalizeConfig",
    "normalize_config",
    "notify_context",
    "parseFlags",
    "parseLabels",
    "parse_flags",
    "parse_labels",
    "resolve_daemon_factory",
    "restartRunner",
    "restart_runner",
    "runnerConfigFromOptions",
    "runnerVersion",
    "runner_flagset",
    "runner_version",
    "syscall_exec",
    "update_ready_error",
    "version",
]