"""agentflow: HHCortex platform service entry point.

The module intentionally tolerates partially available sibling packages: heavy collaborators (storage, HTTP server, engine, managed CLI, browser image) are imported lazily and every boundary accepts injected fakes so tests never need MySQL, Docker, or a real socket.
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import os
import re
import signal as signal_module
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Self, TextIO

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

ENV_LISTEN_FD = "AGENTFLOW_LISTEN_FD"
ENV_READY_FD = "AGENTFLOW_READY_FD"
HANDOVER_STATUS = "serving; reload performs a handover"
HANDOVER_READY_TIMEOUT = 60.0
DEFAULT_DRAIN_TIMEOUT = 7200.0
DEFAULT_CLI_TIMEOUT = 80 * 60.0
DEFAULT_RUN_LEASE_TTL = 30.0

envListenFD = ENV_LISTEN_FD
envReadyFD = ENV_READY_FD
handoverStatus = HANDOVER_STATUS
handoverReadyTimeout = HANDOVER_READY_TIMEOUT
defaultDrainTimeout = DEFAULT_DRAIN_TIMEOUT

# ---------------------------------------------------------------------------
# Errors and context helpers
# ---------------------------------------------------------------------------


class ContextCanceled(Exception):
    """Cancellation sentinel error."""

    def __init__(self, message: str = "context canceled") -> None:
        super().__init__(message)


class ContextDeadlineExceeded(Exception):
    """Deadline-exceeded sentinel error."""

    def __init__(self, message: str = "context deadline exceeded") -> None:
        super().__init__(message)


CONTEXT_CANCELED = ContextCanceled()
CONTEXT_DEADLINE_EXCEEDED = ContextDeadlineExceeded()
contextCanceled = CONTEXT_CANCELED
contextDeadlineExceeded = CONTEXT_DEADLINE_EXCEEDED


class HandoverError(Exception):
    """A reload handover failed; the predecessor keeps serving."""


class FlagParseError(Exception):
    """Invalid command-line flag syntax."""


class FlagHelp(Exception):
    """The -h/-help flag was requested."""


def _ctx_error(ctx: Any) -> BaseException | None:
    """Return the context's error value (if the fake context exposes one)."""
    if ctx is None:
        return None
    err = getattr(ctx, "err", None)
    if callable(err):
        try:
            value = err()
        except Exception:
            value = None
        if value:
            if isinstance(value, BaseException):
                return value
            return RuntimeError(str(value))
    return None


def ctx_cancelled(ctx: Any) -> bool:
    """Check cancellation for context-like, asyncio or thread contexts."""
    if ctx is None:
        return False
    if isinstance(ctx, (threading.Event, asyncio.Event)):
        return ctx.is_set()
    if isinstance(ctx, asyncio.Task):
        return ctx.cancelled()
    err = _ctx_error(ctx)
    if err is not None:
        text = str(err).lower()
        if "cancel" in text or "deadline" in text:
            return True
    for name in ("cancelled", "is_set", "done"):
        attr = getattr(ctx, name, None)
        if callable(attr):
            try:
                if bool(attr()):
                    return True
            except Exception:
                continue
    return False


def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return value
    return value


async def _await_maybe(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _run_coroutine(coro: Awaitable[Any]) -> Any:
    """Run *coro* even when the caller already has a running event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    result: dict[str, Any] = {}

    def _target() -> None:
        try:
            result["value"] = asyncio.run(coro)
        except BaseException as exc:
            result["error"] = exc

    thread = threading.Thread(target=_target, daemon=True)
    thread.start()
    thread.join()
    if "error" in result:
        raise result["error"]
    return result.get("value")


def _call_async(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    value = func(*args, **kwargs)
    if inspect.isawaitable(value):
        return _run_coroutine(value)
    return value


# --- Log output ---


def _stderr() -> TextIO:
    return sys.stderr


def _stdout() -> TextIO:
    return sys.stdout


def log_line(message: str) -> None:
    print(message, file=_stderr(), flush=True)


def log_fatal(message: Any) -> None:
    log_line(str(message))


def _go_bool(value: bool) -> str:
    return "true" if value else "false"


def _go_value(value: Any) -> str:
    if isinstance(value, bool):
        return _go_bool(value)
    if value is None:
        return "<nil>"
    return str(value)


def _go_quote(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


# --- Duration, integer and boolean parsing ---

_DURATION_TOKEN_RE = re.compile(r"(\d+(?:\.\d*)?|\.\d+)(ns|us|µs|μs|ms|s|m|h)")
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


def parse_go_duration(raw: str) -> float | None:
    """Parse a duration string such as ``10m`` or ``1m30s`` into seconds; return None when invalid."""
    value = raw or ""
    if value == "":
        return None
    sign = 1.0
    if value[0] in "+-":
        if value[0] == "-":
            sign = -1.0
        value = value[1:]
    if value == "0":
        return 0.0
    if value == "":
        return None
    total = 0.0
    index = 0
    for match in _DURATION_TOKEN_RE.finditer(value):
        if match.start() != index:
            return None
        total += float(match.group(1)) * _DURATION_UNITS[match.group(2)]
        index = match.end()
    if index != len(value):
        return None
    return sign * total


parseGoDuration = parse_go_duration


def format_go_duration(seconds: float) -> str:
    """Format a duration in seconds as a compact duration string."""
    if seconds == 0:
        return "0s"
    negative = seconds < 0
    total_ns = round(abs(seconds) * 1e9)
    if total_ns == 0:
        text = "0s"
    elif total_ns >= 1_000_000_000:
        secs, ns = divmod(total_ns, 1_000_000_000)
        hours, secs = divmod(secs, 3600)
        minutes, secs = divmod(secs, 60)
        frac = ("." + f"{ns:09d}".rstrip("0")) if ns else ""
        parts: list[str] = []
        if hours:
            parts.append(f"{hours}h")
            parts.append(f"{minutes}m")
        elif minutes:
            parts.append(f"{minutes}m")
        parts.append(f"{secs}{frac}s")
        text = "".join(parts)
    elif total_ns >= 1_000_000:
        text = _format_fraction(total_ns / 1_000_000) + "ms"
    elif total_ns >= 1_000:
        text = _format_fraction(total_ns / 1_000) + "µs"
    else:
        text = f"{total_ns}ns"
    return "-" + text if negative and text != "0s" else text


formatGoDuration = format_go_duration


def _format_fraction(value: float) -> str:
    return f"{value:.6f}".rstrip("0").rstrip(".")


def _go_duration_suffix(seconds: float) -> str:
    text = format_go_duration(seconds)
    return text


def _parse_go_bool(raw: str) -> bool:
    if raw in ("1", "t", "T", "TRUE", "true", "True"):
        return True
    if raw in ("0", "f", "F", "FALSE", "false", "False"):
        return False
    raise ValueError("parse error")


_INT64_MIN = -(1 << 63)
_INT64_MAX = (1 << 63) - 1


def _parse_go_int(raw: str) -> int:
    """strconv.ParseInt(raw, 0, 64) semantics."""
    if not isinstance(raw, str) or raw == "":
        raise ValueError("parse error")
    sign = 1
    body = raw
    if body[0] in "+-":
        if body[0] == "-":
            sign = -1
        body = body[1:]
    if body == "":
        raise ValueError("parse error")
    base = 10
    digits = body
    if body.startswith(("0x", "0X")):
        base, digits = 16, body[2:]
    elif body.startswith(("0b", "0B")):
        base, digits = 2, body[2:]
    elif body.startswith(("0o", "0O")):
        base, digits = 8, body[2:]
    elif body.startswith("0") and len(body) > 1:
        base, digits = 8, body[1:]
    if "_" in digits:
        # Underscores are only allowed between digits or after a base prefix; reject
        # obvious misuse.
        if digits.startswith("_") or digits.endswith("_") or "__" in digits:
            raise ValueError("parse error")
        digits = digits.replace("_", "")
    if digits == "":
        raise ValueError("parse error")
    try:
        value = int(digits, base)
    except ValueError:
        raise ValueError("parse error") from None
    if not raw.lstrip("+-").lower().startswith(("0x", "0b", "0o")) and raw != digits:
        # Leading-zero octal strings containing 8/9 already failed above.
        pass
    value *= sign
    if value < _INT64_MIN or value > _INT64_MAX:
        raise ValueError("value out of range")
    return value


def _parse_go_atoi(raw: str) -> int | None:
    if not isinstance(raw, str) or not re.fullmatch(r"[+-]?[0-9]+", raw):
        return None
    value = int(raw, 10)
    if value < _INT64_MIN or value > _INT64_MAX:
        return None
    return value


# --- Flag parsing ---


@dataclass
class FlagDef:
    name: str
    kind: str  # string | int | duration | bool
    default: Any
    usage: str


@dataclass
class ParsedFlags:
    values: dict[str, Any]
    positionals: list[str] = field(default_factory=list)

    def get(self, name: str, default: Any = None) -> Any:
        return self.values.get(name, default)

    def __getitem__(self, name: str) -> Any:
        return self.values[name]


class FlagSet:
    """Minimal command-line flag parser with stable error strings."""

    def __init__(self, program: str = "agentflow") -> None:
        self.program = program
        self.defs: list[FlagDef] = []
        self._by_name: dict[str, FlagDef] = {}

    def define(self, name: str, kind: str, default: Any, usage: str) -> None:
        if name in self._by_name:
            raise ValueError(f"flag redefined: {name}")
        flag = FlagDef(name, kind, default, usage)
        self.defs.append(flag)
        self._by_name[name] = flag

    def string(self, name: str, default: str, usage: str) -> str:
        self.define(name, "string", default, usage)
        return default

    def integer(self, name: str, default: int, usage: str) -> int:
        self.define(name, "int", default, usage)
        return default

    def int(self, name: str, default: int, usage: str) -> int:
        return self.integer(name, default, usage)

    def duration(self, name: str, default: float, usage: str) -> float:
        self.define(name, "duration", default, usage)
        return default

    def boolean(self, name: str, default: bool, usage: str) -> bool:
        self.define(name, "bool", default, usage)
        return default

    def bool(self, name: str, default: bool, usage: str) -> bool:
        return self.boolean(name, default, usage)

    def usage_text(self) -> str:
        lines = [f"Usage of {self.program}:"]
        for flag in sorted(self.defs, key=lambda item: item.name):
            suffix = ""
            if flag.kind != "bool":
                suffix = f" {flag.kind}"
            lines.append(f"  -{flag.name}{suffix}")
            default = flag.default
            show_default = False
            if flag.kind == "string":
                show_default = default != ""
                default_text = default
            elif flag.kind == "int":
                show_default = default != 0
                default_text = str(default)
            elif flag.kind == "duration":
                show_default = default != 0
                default_text = format_go_duration(float(default))
            else:
                show_default = bool(default)
                default_text = _go_bool(bool(default))
            usage = flag.usage
            if show_default:
                usage = f'{usage} (default "{default_text}")' if flag.kind == "string" else (
                    f"{usage} (default {default_text})"
                )
            lines.append(f"    \t{usage}")
        return "\n".join(lines) + "\n"

    def parse(self, argv: list[str]) -> ParsedFlags:
        values: dict[str, Any] = {}
        for flag in self.defs:
            values[flag.name] = flag.default
        args = list(argv)
        positionals: list[str] = []
        index = 0
        while index < len(args):
            arg = args[index]
            index += 1
            if arg == "--":
                positionals.extend(args[index:])
                break
            if not arg.startswith("-") or arg == "-":
                positionals.extend(args[index - 1 :])
                break
            name_part = arg[2:] if arg.startswith("--") else arg[1:]
            if name_part.startswith(("-", "=")):
                raise FlagParseError(f"bad flag syntax: {arg}")
            if "=" in name_part:
                name, value_text = name_part.split("=", 1)
                has_value = True
            else:
                name, value_text = name_part, ""
                has_value = False
            if name in ("h", "help"):
                raise FlagHelp()
            flag = self._by_name.get(name)
            if flag is None:
                raise FlagParseError(f"flag provided but not defined: -{name}")
            if not has_value:
                if flag.kind == "bool":
                    value_text = "true"
                else:
                    if index >= len(args):
                        raise FlagParseError(f"flag needs an argument: -{name}")
                    value_text = args[index]
                    index += 1
            try:
                values[name] = self._convert(flag, value_text)
            except ValueError as err:
                raise FlagParseError(
                    f'invalid value {_go_quote(value_text)} for flag -{name}: {err}'
                ) from None
        return ParsedFlags(values=values, positionals=positionals)

    def _convert(self, flag: FlagDef, raw: str) -> Any:
        if flag.kind == "string":
            return raw
        if flag.kind == "int":
            return _parse_go_int(raw)
        if flag.kind == "duration":
            parsed = parse_go_duration(raw)
            if parsed is None:
                raise ValueError(f"time: invalid duration {_go_quote(raw)}")
            return parsed
        if flag.kind == "bool":
            return _parse_go_bool(raw)
        raise ValueError("parse error")


@dataclass
class AgentflowOptions:
    addr: str = ""
    workspaces: str = ""
    worker_concurrency: int = 8
    basic_user: str = ""
    basic_pass: str = ""
    mcp_token: str = ""
    tls_cert: str = ""
    tls_key: str = ""
    mysql_dsn: str = ""
    role: str = ""
    cli_action: str = ""
    cli_provider: str = ""
    cli_timeout: float = DEFAULT_CLI_TIMEOUT
    browser_image: bool = False
    credential_action: str = ""
    args: list[str] = field(default_factory=list)

    @property
    def workerConcurrency(self) -> int:
        return self.worker_concurrency

    @property
    def basicUser(self) -> str:
        return self.basic_user

    @property
    def basicPass(self) -> str:
        return self.basic_pass

    @property
    def mcpToken(self) -> str:
        return self.mcp_token

    @property
    def tlsCert(self) -> str:
        return self.tls_cert

    @property
    def tlsKey(self) -> str:
        return self.tls_key

    @property
    def mysqlDsn(self) -> str:
        return self.mysql_dsn

    @property
    def roleFlag(self) -> str:
        return self.role

    @property
    def cliAction(self) -> str:
        return self.cli_action

    @property
    def cliProvider(self) -> str:
        return self.cli_provider

    @property
    def cliTimeout(self) -> float:
        return self.cli_timeout

    @property
    def browserImage(self) -> bool:
        return self.browser_image

    @property
    def credentialAction(self) -> str:
        return self.credential_action


def agentflow_flagset(program: str = "agentflow") -> FlagSet:
    fs = FlagSet(program)
    fs.string("addr", "", "HTTP listen address; overrides AGENTFLOW_HTTP_PORT")
    fs.string("workspaces", "", "sandbox workspace root")
    fs.int("worker-concurrency", 8, "maximum concurrent node sandboxes for this worker")
    fs.string("basic-user", "", "optional HTTP Basic Auth username")
    fs.string("basic-pass", "", "optional HTTP Basic Auth password")
    fs.string("mcp-token", "", "MCP gateway bearer token (or set AGENTFLOW_MCP_TOKEN env)")
    fs.string("tls-cert", "", "optional TLS certificate path")
    fs.string("tls-key", "", "optional TLS private key path")
    fs.string("mysql-dsn", "", "MySQL DSN; overrides AGENTFLOW_MYSQL_DSN. MySQL is the only data source.")
    fs.string("role", "", "process role: api, worker, or all (default all)")
    fs.string(
        "cli-action",
        "",
        "local managed CLI administration: status, update, or rollback; exits without starting services",
    )
    fs.string("cli-provider", "", "managed CLI provider to roll back")
    fs.duration("cli-timeout", DEFAULT_CLI_TIMEOUT, "total managed CLI operation timeout")
    fs.boolean("browser-image", False, "build or pull the agent browser sidecar image, print its name and exit")
    fs.string(
        "credential-action",
        "",
        "Bot credential administration: status or reencrypt; exits without starting services",
    )
    return fs


def parse_flags(argv: list[str], program: str = "agentflow") -> AgentflowOptions:
    parsed = agentflow_flagset(program).parse(argv)
    values = parsed.values
    return AgentflowOptions(
        addr=values["addr"],
        workspaces=values["workspaces"],
        worker_concurrency=values["worker-concurrency"],
        basic_user=values["basic-user"],
        basic_pass=values["basic-pass"],
        mcp_token=values["mcp-token"],
        tls_cert=values["tls-cert"],
        tls_key=values["tls-key"],
        mysql_dsn=values["mysql-dsn"],
        role=values["role"],
        cli_action=values["cli-action"],
        cli_provider=values["cli-provider"],
        cli_timeout=values["cli-timeout"],
        browser_image=values["browser-image"],
        credential_action=values["credential-action"],
        args=list(parsed.positionals),
    )


parseFlags = parse_flags


# ---------------------------------------------------------------------------
# .env loading
# ---------------------------------------------------------------------------


def apply_dotenv_text(text: str) -> None:
    for line in text.split("\n"):
        line = line.strip()
        if line == "" or line.startswith("#"):
            continue
        line = line.removeprefix("export ")
        key, sep, value = line.partition("=")
        if not sep:
            continue
        key = key.strip()
        value = value.strip().strip("\"'")
        if key != "" and os.environ.get(key, "") == "":
            os.environ[key] = value


def _default_executable() -> str:
    argv0 = sys.argv[0] if sys.argv else ""
    if argv0:
        return os.path.abspath(argv0)
    if sys.executable:
        return os.path.abspath(sys.executable)
    return ""


def load_dotenv(*, cwd: str | None = None, executable: str | None = None) -> None:
    """Load KEY=VALUE pairs from the first .env found (cwd/parents/exe dir)."""
    candidates: list[str] = []
    try:
        base = os.getcwd() if cwd is None else cwd
    except OSError:
        base = ""
    if base:
        directory = os.path.abspath(base)
        for _ in range(4):
            candidates.append(os.path.join(directory, ".env"))
            parent = os.path.dirname(directory)
            if parent == directory:
                break
            directory = parent
    exe = _default_executable() if executable is None else executable
    if exe:
        candidates.append(os.path.join(os.path.dirname(os.path.abspath(exe)), ".env"))
    for path in candidates:
        try:
            with open(path, encoding="utf-8", errors="surrogateescape") as handle:
                text = handle.read()
        except OSError:
            continue
        apply_dotenv_text(text)
        return


loadDotEnv = load_dotenv


# ---------------------------------------------------------------------------
# Helper CLI dispatch (mcp / git credential shims)
# ---------------------------------------------------------------------------


async def _run_mcp_call_cli_async(args: list[str], stdout: Any = None, stderr: Any = None) -> bool:
    try:
        from hhcortex.runtime import mcp_call
    except ImportError:
        return False
    runner = getattr(mcp_call, "run_mcp_call_cli", None)
    if not callable(runner):
        return False
    result = runner(args, stdout=stdout, stderr=stderr) if _accepts_kwargs(runner) else runner(args)
    if inspect.isawaitable(result):
        result = await result
    return bool(result)


def run_mcp_call_cli(args: list[str], stdout: Any = None, stderr: Any = None) -> bool:
    """Dispatch hidden MCP helper CLI; raises SystemExit with its status code."""
    return _call_async(_run_mcp_call_cli_async, list(args), stdout=stdout, stderr=stderr)


runMCPCallCLI = run_mcp_call_cli


def run_git_helper_cli(args: list[str]) -> int | None:
    try:
        from hhcortex.runtime import git_credential_helper
    except ImportError:
        return None
    runner = getattr(git_credential_helper, "run_git_helper_cli", None)
    if not callable(runner):
        return None
    return runner(list(args))


runGitHelperCLI = run_git_helper_cli


def _accepts_kwargs(func: Callable[..., Any]) -> bool:
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.kind == inspect.Parameter.VAR_KEYWORD:
            return True
    return "stdout" in sig.parameters or "stderr" in sig.parameters


def _exit_code(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, int):
        return code
    return 1


# ---------------------------------------------------------------------------
# Role / workspace / drain timeout
# ---------------------------------------------------------------------------


def resolve_role(override: str) -> str:
    role = (override or "").strip().lower()
    if role == "":
        role = (os.environ.get("AGENTFLOW_ROLE", "") or "").strip().lower()
    if role == "":
        role = "all"
    if role in ("api", "worker", "all"):
        return role
    raise ValueError(f"invalid role {_go_quote(role)} (want api, worker, or all)")


resolveRole = resolve_role


def resolve_workspace_root(override: str) -> str:
    root = (override or "").strip()
    if root != "":
        return root
    home = ""
    try:
        home = os.path.expanduser("~")
    except Exception as err:
        raise ValueError(f"resolve default sandbox workspace root: {err}") from err
    if home == "~" or not home or not home.strip():
        raise ValueError("resolve default sandbox workspace root: user home is empty")
    return os.path.join(home, ".agentflow", "workspace")


resolveWorkspaceRoot = resolve_workspace_root


def resolve_drain_timeout() -> float:
    timeout = DEFAULT_DRAIN_TIMEOUT
    raw = (os.environ.get("AGENTFLOW_DRAIN_TIMEOUT", "") or "").strip()
    if raw != "":
        parsed = parse_go_duration(raw)
        if parsed is not None and parsed > 0:
            timeout = parsed
    return timeout


resolveDrainTimeout = resolve_drain_timeout


# ---------------------------------------------------------------------------
# Managed CLI administration
# ---------------------------------------------------------------------------


def _coerce_timeout(timeout: Any) -> float:
    if hasattr(timeout, "total_seconds"):
        return float(timeout.total_seconds())
    if isinstance(timeout, str):
        parsed = parse_go_duration(timeout)
        if parsed is None:
            raise ValueError("parse error")
        return parsed
    return float(timeout)


def _unavailable(name: str, exc: BaseException | None = None) -> NotImplementedError:
    detail = f": {exc}" if exc is not None else ""
    return NotImplementedError(f"hhcortex managed CLI component is unavailable ({name}){detail}")


def _default_state_reader(root: str) -> Any:
    try:
        from hhcortex import managedcli
    except ImportError as exc:  # pragma: no cover - package always present in tests
        raise _unavailable("managedcli.read_state", exc) from exc
    reader = getattr(managedcli, "read_state", None) or getattr(managedcli, "ReadState", None)
    if not callable(reader):
        raise _unavailable("managedcli.read_state")
    return reader(root)


def _default_new_manager(root: str) -> Any:
    try:
        from hhcortex import managedcli
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("managedcli.new_manager", exc) from exc
    factory = getattr(managedcli, "new_manager", None) or getattr(managedcli, "NewManager", None)
    if not callable(factory):
        raise _unavailable("managedcli.new_manager")
    return factory(root)


def _json_line(value: Any) -> str:
    try:
        from hhcortex.managedcli import jsonutil
    except ImportError:  # pragma: no cover - local fallback
        jsonutil = None
    if jsonutil is not None:
        payload = jsonutil.to_jsonable(value)
    elif hasattr(value, "to_dict"):
        payload = value.to_dict()
    else:
        payload = value
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False) + "\n"


async def _close_manager(manager: Any) -> None:
    if manager is None:
        return
    for name in ("aclose", "close"):
        method = getattr(manager, name, None)
        if callable(method):
            try:
                await _await_maybe(method())
            except Exception:
                pass
            return
    client = getattr(manager, "Client", None) or getattr(manager, "client", None)
    if client is not None:
        for name in ("aclose", "close"):
            method = getattr(client, name, None)
            if callable(method):
                try:
                    await _await_maybe(method())
                except Exception:
                    pass
                return


def _empty_report() -> Any:
    try:
        from hhcortex.managedcli import models
    except ImportError:  # pragma: no cover
        return {}
    report_cls = getattr(models, "Report", None)
    if report_cls is None:
        return {}
    return report_cls()


async def _run_cli_async(
    ctx: Any,
    action: str,
    provider: str,
    timeout: Any,
    stdout: TextIO | None,
    *,
    manager_factory: Callable[[str], Any] | None = None,
    state_reader: Callable[[str], Any] | None = None,
) -> None:
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT", "") or "").strip()
    timeout_seconds = _coerce_timeout(timeout)
    if root == "" or timeout_seconds <= 0:
        raise ValueError("AGENTFLOW_MANAGED_CLI_ROOT and a positive -cli-timeout are required")
    if action not in ("status", "update", "rollback"):
        raise ValueError("invalid -cli-action: choose status, update, or rollback")
    if action != "rollback" and provider != "":
        raise ValueError("-cli-provider is only supported with rollback")

    deadline = time.monotonic() + timeout_seconds
    if ctx_cancelled(ctx):
        raise CONTEXT_CANCELED
    if time.monotonic() >= deadline:
        raise CONTEXT_DEADLINE_EXCEEDED

    out = stdout if stdout is not None else _stdout()
    reader = state_reader or _default_state_reader

    def _write(text: str) -> None:
        out.write(text)
        flush = getattr(out, "flush", None)
        if callable(flush):
            flush()

    if action == "status":
        state = await _await_maybe(reader(root))
        if ctx_cancelled(ctx):
            raise CONTEXT_CANCELED
        if time.monotonic() >= deadline:
            raise CONTEXT_DEADLINE_EXCEEDED
        _write(_json_line(state))
        return

    factory = manager_factory or _default_new_manager
    manager = await _await_maybe(factory(root))
    try:
        if ctx_cancelled(ctx):
            raise CONTEXT_CANCELED
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise CONTEXT_DEADLINE_EXCEEDED

        async def _operate() -> Any:
            if action == "rollback":
                method = getattr(manager, "rollback", None) or getattr(manager, "Rollback", None)
            else:
                method = getattr(manager, "update", None) or getattr(manager, "Update", None)
            if not callable(method):
                raise _unavailable(f"manager.{action}")
            arg = (provider,) if action == "rollback" else ()
            return await _await_maybe(method(*arg))

        try:
            report = await asyncio.wait_for(_operate(), timeout=remaining)
        except TimeoutError:
            raise CONTEXT_DEADLINE_EXCEEDED from None
        except asyncio.CancelledError:
            raise CONTEXT_CANCELED from None
        except Exception as err:
            report = getattr(err, "report", None)
            encoded = report if report is not None else _empty_report()
            with contextlib.suppress(Exception):
                _write(_json_line(encoded))
            if str(err).strip() == "context deadline exceeded":
                raise CONTEXT_DEADLINE_EXCEEDED from err
            if str(err).strip() == "context canceled":
                raise CONTEXT_CANCELED from err
            raise
        if ctx_cancelled(ctx):
            raise CONTEXT_CANCELED
        _write(_json_line(report))
    finally:
        await _close_manager(manager)


def run_cli_async(
    ctx: Any,
    action: str,
    provider: str,
    timeout: Any,
    stdout: TextIO | None,
    *,
    manager_factory: Callable[[str], Any] | None = None,
    state_reader: Callable[[str], Any] | None = None,
) -> Awaitable[None]:
    return _run_cli_async(
        ctx,
        action,
        provider,
        timeout,
        stdout,
        manager_factory=manager_factory,
        state_reader=state_reader,
    )


def run_cli(
    ctx: Any,
    action: str,
    provider: str,
    timeout: Any,
    stdout: TextIO | None = None,
    *,
    manager_factory: Callable[[str], Any] | None = None,
    state_reader: Callable[[str], Any] | None = None,
) -> None:
    _run_coroutine(
        _run_cli_async(
            ctx,
            action,
            provider,
            timeout,
            stdout,
            manager_factory=manager_factory,
            state_reader=state_reader,
        )
    )


runCLI = run_cli


def _default_managedcli_start(root: str) -> Callable[[], Awaitable[None]]:
    try:
        from hhcortex import managedcli
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("managedcli.Start", exc) from exc
    starter = getattr(managedcli, "Start", None) or getattr(managedcli, "start", None)
    if not callable(starter):
        raise _unavailable("managedcli.Start")
    return starter(root)


def _noop() -> None:
    return None


def start_managed_cli_updates(
    ctx: Any,
    role: str,
    execute_runs: bool,
    *,
    start_fn: Callable[[str], Callable[[], Awaitable[None]]] | None = None,
) -> Callable[[], None]:
    """Start the background daily managed CLI updater; returns an idempotent stop."""
    root = (os.environ.get("AGENTFLOW_MANAGED_CLI_ROOT", "") or "").strip()
    if not execute_runs or role not in ("worker", "all") or root == "":
        return _noop
    if ctx_cancelled(ctx):
        return _noop

    starter = start_fn or _default_managedcli_start
    stop_lock = threading.Lock()
    stop_requested = False
    started = threading.Event()
    finished = threading.Event()
    state: dict[str, Any] = {}

    def _thread_main() -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:

            async def _run() -> None:
                stop_async = await _await_maybe(starter(root))
                stop_event = asyncio.Event()
                state["stop_event"] = stop_event
                state["stop_async"] = stop_async
                started.set()
                while not stop_event.is_set() and not ctx_cancelled(ctx):
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=0.05)
                    except TimeoutError:
                        pass
                if stop_async is not None:
                    await _await_maybe(stop_async())

            loop.run_until_complete(_run())
        except Exception as err:
            log_line(f"managed CLI updater: {err}")
        finally:
            started.set()
            with contextlib.suppress(Exception):
                loop.run_until_complete(loop.shutdown_asyncgens())
            loop.close()
            finished.set()

    thread = threading.Thread(target=_thread_main, name="managed-cli-updater", daemon=True)
    thread.start()

    def stop() -> None:
        nonlocal stop_requested
        with stop_lock:
            if stop_requested:
                return
            stop_requested = True
        if not started.wait(timeout=5.0):
            return
        stop_event = state.get("stop_event")
        if stop_event is not None:
            loop = getattr(stop_event, "_loop", None)
            if loop is not None and not loop.is_closed():
                with contextlib.suppress(RuntimeError):
                    loop.call_soon_threadsafe(stop_event.set)
        finished.wait(timeout=3.0)
        if thread.is_alive():
            thread.join(timeout=3.0)

    return stop


startManagedCLIUpdates = start_managed_cli_updates


# ---------------------------------------------------------------------------
# Bot credential administration
# ---------------------------------------------------------------------------


def _resolve_method(target: Any, names: tuple[str, ...]) -> Callable[..., Any] | None:
    if target is None:
        return None
    for name in names:
        method = getattr(target, name, None)
        if callable(method):
            return method
    return None


def _credential_method(store: Any, names: tuple[str, ...]) -> Callable[..., Any] | None:
    method = _resolve_method(store, names)
    if method is not None:
        return method
    users = getattr(store, "users", None)
    return _resolve_method(users, names)


def _empty_credential_report() -> Any:
    try:
        from hhcortex.repo.bot_credentials import CredentialReport
    except ImportError:  # pragma: no cover
        class _FallbackReport:
            def __init__(self) -> None:
                self.current_kid = ""
                self.total = 0
                self.plaintext = 0
                self.by_kid: dict[str, int] = {}
                self.rewrapped = 0
                self.skipped = 0
                self.failed: list[str] = []

            def __str__(self) -> str:
                return "current_kid= total=0 plaintext=0 rewrapped=0 skipped=0 failed=0"

        return _FallbackReport()
    return CredentialReport()


async def _run_credential_action_async(store: Any, action: str, out: TextIO | None) -> None:
    if action not in ("status", "reencrypt"):
        raise ValueError("-credential-action must be status or reencrypt")
    out_stream = out if out is not None else _stdout()
    missing_exc: tuple[type[BaseException], ...]
    try:
        from hhcortex import credcrypt

        candidates = [
            getattr(credcrypt, "CredentialKeyMissing", None),
            getattr(credcrypt, "ErrKeyMissing", None),
        ]
        unique: list[type[BaseException]] = []
        for candidate in candidates:
            if (
                isinstance(candidate, type)
                and issubclass(candidate, BaseException)
                and candidate not in unique
            ):
                unique.append(candidate)
        missing_exc = tuple(unique)
    except ImportError:  # pragma: no cover
        missing_exc = ()

    if action == "status":
        method = _credential_method(store, ("bot_credential_status", "BotCredentialStatus"))
    else:
        method = _credential_method(store, ("reencrypt_bot_credentials", "ReencryptBotCredentials"))
    report: Any = None
    err: BaseException | None = None
    if method is None:
        err = AttributeError(f"store does not implement {action}")
    else:
        try:
            report = await _await_maybe(method())
        except Exception as exc:
            err = exc
            report = getattr(exc, "report", None)
            if report is None and missing_exc and isinstance(exc, missing_exc):
                report = _empty_credential_report()
    if err is not None and not (missing_exc and isinstance(err, missing_exc)):
        raise err
    if report is None:
        report = _empty_credential_report()
    out_stream.write(f"bot credentials {action}: {report}\n")
    failed = list(getattr(report, "failed", []) or [])
    for failure in failed:
        out_stream.write(f"failed {failure}\n")
    flush = getattr(out_stream, "flush", None)
    if callable(flush):
        flush()
    if err is not None:
        raise RuntimeError(f"AGENTFLOW_CREDENTIAL_KEYS is required for reencrypt: {err}")
    if failed:
        raise RuntimeError(f"{len(failed)} credential(s) failed")


def run_credential_action(store: Any, action: str, out: TextIO | None = None) -> None:
    _run_coroutine(_run_credential_action_async(store, action, out))


runCredentialAction = run_credential_action


# --- Handover primitives ---


def _listener_file(ln: Any) -> Any:
    for name in ("File", "file"):
        method = getattr(ln, name, None)
        if callable(method):
            return method()
    dup = getattr(ln, "dup", None)
    if callable(dup):
        return dup()
    raise _NoFileMethod


def _wrap_inherited_fd(fd: int) -> Any:
    try:
        import socket as socket_module

        return socket_module.socket(fileno=os.dup(fd))
    except Exception as err:
        raise OSError(str(err)) from err


def inherited_listener(file_listener: Callable[[int], Any] | None = None) -> Any | None:
    raw = (os.environ.get(ENV_LISTEN_FD, "") or "").strip()
    if raw == "":
        return None
    os.environ.pop(ENV_LISTEN_FD, None)
    fd = _parse_go_atoi(raw)
    if fd is None or fd < 3:
        raise ValueError(f"invalid {ENV_LISTEN_FD} {_go_quote(raw)}")
    wrap = file_listener or _wrap_inherited_fd
    try:
        return wrap(fd)
    except Exception as err:
        raise OSError(f"inherit listener fd {fd}: {err}") from err


inheritedListener = inherited_listener


def _default_tcp_listen(addr: str) -> Any:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        host, port = _split_host_port(addr)
        sock.bind((host, port))
        sock.listen(128)
    except Exception:
        sock.close()
        raise
    return sock


def _split_host_port(addr: str) -> tuple[str, int]:
    address = addr or ":http"
    if address.startswith("["):
        end = address.find("]")
        if end < 0 or end + 1 >= len(address) or address[end + 1] != ":":
            raise ValueError(f"invalid listen address {_go_quote(address)}")
        host = address[1:end]
        port_text = address[end + 2 :]
    elif ":" in address:
        host, port_text = address.rsplit(":", 1)
    else:
        host, port_text = "", address
    if port_text == "http":
        port = 80
    else:
        try:
            port = int(port_text)
        except ValueError:
            raise ValueError(f"invalid listen address {_go_quote(address)}") from None
    return host or "", port


def listen_main(
    addr: str,
    *,
    listen: Callable[[str], Any] | None = None,
    file_listener: Callable[[int], Any] | None = None,
) -> tuple[Any, bool]:
    inherited = inherited_listener(file_listener)
    if inherited is not None:
        return inherited, True
    target = addr if addr != "" else ":http"
    bind = listen or _default_tcp_listen
    return bind(target), False


listenMain = listen_main


def _listener_address(ln: Any) -> str:
    for name in ("Addr", "addr", "get_addr"):
        value = getattr(ln, name, None)
        if callable(value):
            try:
                value = value()
            except Exception:
                continue
        if value is not None:
            return str(value)
    getsockname = getattr(ln, "getsockname", None)
    if callable(getsockname):
        try:
            addr = getsockname()
            if isinstance(addr, tuple) and len(addr) >= 2:
                host = addr[0]
                if host in ("", "0.0.0.0", "::"):
                    return f":{addr[1]}"
                return f"{host}:{addr[1]}"
        except Exception:
            pass
    return ""


def _default_sd_sender(address: str, state: str) -> None:
    if not hasattr(socket, "AF_UNIX"):
        raise OSError("unixgram sockets are not supported on this platform")
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        sock.sendto(state.encode("utf-8"), address)
    finally:
        sock.close()


def sd_notify(state: str, sender: Callable[[str, str], Any] | None = None) -> None:
    address = os.environ.get("NOTIFY_SOCKET", "")
    if address == "":
        return
    if address.startswith("@"):
        address = "\x00" + address[1:]
    send = sender or _default_sd_sender
    result = send(address, state)
    if inspect.isawaitable(result):  # pragma: no cover - sync API contract
        _run_coroutine(result)
    return


sdNotify = sd_notify


def signal_ready(
    status: str,
    *,
    sender: Callable[[str, str], Any] | None = None,
    pid: int | None = None,
) -> None:
    process_id = os.getpid() if pid is None else int(pid)
    payload = f"MAINPID={process_id}\nREADY=1\nSTATUS={status}\n"
    try:
        sd_notify(payload, sender=sender)
    except Exception as err:
        print(f"sd_notify: {err}", file=_stderr(), flush=True)
    raw = (os.environ.get(ENV_READY_FD, "") or "").strip()
    if raw == "":
        return
    os.environ.pop(ENV_READY_FD, None)
    fd = _parse_go_atoi(raw)
    if fd is None or fd < 3:
        return
    try:
        os.write(fd, b"ready\n")
    except OSError:
        pass
    with contextlib.suppress(OSError):
        os.close(fd)


signalReady = signal_ready


def without_handover_env(env: Any) -> Any:
    if isinstance(env, Mapping):
        return {
            key: value
            for key, value in env.items()
            if key not in (ENV_LISTEN_FD, ENV_READY_FD)
        }
    if isinstance(env, tuple):
        return tuple(item for item in env if not _is_handover_env_entry(item))
    return [item for item in (env or []) if not _is_handover_env_entry(item)]


withoutHandoverEnv = without_handover_env


def _is_handover_env_entry(entry: Any) -> bool:
    text = str(entry)
    return text.startswith((ENV_LISTEN_FD + "=", ENV_READY_FD + "="))


class _NoFileMethod(Exception):
    """This listener does not expose a raw file descriptor."""


class _ProcessExit(Exception):
    def __init__(self, text: str) -> None:
        super().__init__(text)


def _coerce_seconds(value: Any) -> float:
    if hasattr(value, "total_seconds"):
        return float(value.total_seconds())
    if isinstance(value, str):
        parsed = parse_go_duration(value)
        if parsed is None:
            raise ValueError(f"time: invalid duration {_go_quote(value)}")
        return parsed
    return float(value)


def _fd_of(handle: Any) -> int | None:
    if handle is None:
        return None
    if isinstance(handle, int):
        return handle
    fileno = getattr(handle, "fileno", None)
    if callable(fileno):
        try:
            return int(fileno())
        except Exception:
            return None
    return None


def _close_handle(handle: Any) -> None:
    if handle is None:
        return
    if isinstance(handle, int):
        if handle >= 0:
            with contextlib.suppress(OSError):
                os.close(handle)
        return
    close = getattr(handle, "close", None)
    if callable(close):
        with contextlib.suppress(Exception):
            close()


def _invoke_flexible(func: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    """Call *func* dropping kwargs it cannot accept (supports 0-arg read hooks)."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return func(*args, **kwargs)
    params = list(sig.parameters.values())
    if any(param.kind == inspect.Parameter.VAR_KEYWORD for param in params):
        return func(*args, **kwargs)
    accepted = {key: value for key, value in kwargs.items() if key in sig.parameters}
    positional_capacity = sum(
        1
        for param in params
        if param.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    )
    call_args = args[:positional_capacity]
    # Prepare pending kwargs for positional-only parameters.
    positional_only = [
        param.name for param in params if param.kind == inspect.Parameter.POSITIONAL_ONLY
    ]
    if positional_only and len(call_args) < positional_capacity:
        for name in positional_only:
            if name in kwargs and len(call_args) < positional_capacity:
                call_args = (*call_args, kwargs[name])
                accepted.pop(name, None)
    return func(*call_args, **accepted)


def _default_get_executable() -> str:
    return _default_executable()


def _default_start_process(
    argv: list[str],
    *,
    env: Mapping[str, str],
    pass_fds: tuple[int, ...],
    stdout: Any,
    stderr: Any,
) -> Any:
    import subprocess

    if os.name != "posix":
        raise OSError("handover requires POSIX file descriptor passing")
    return subprocess.Popen(
        argv,
        env=dict(env),
        pass_fds=tuple(pass_fds),
        stdout=stdout,
        stderr=stderr,
    )


def _process_pid(proc: Any) -> int:
    pid = getattr(proc, "pid", None)
    if pid is None:
        pid = getattr(proc, "Pid", 0)
    return int(pid or 0)


def _kill_process(proc: Any) -> None:
    for name in ("kill", "Kill", "terminate"):
        method = getattr(proc, name, None)
        if callable(method):
            try:
                method()
            except Exception:
                pass
            return


def _wait_process_error(proc: Any) -> str:
    try:
        wait = getattr(proc, "wait", None) or getattr(proc, "Wait", None)
        rc = wait() if callable(wait) else 0
    except Exception as err:
        return str(err) or type(err).__name__
    if rc is None or rc == 0:
        return "<nil>"
    if isinstance(rc, int):
        return f"exit status {rc}"
    return str(rc)


def _read_ready_fd(handle: Any) -> bytes:
    if isinstance(handle, int):
        return os.read(handle, 16)
    read = getattr(handle, "read", None)
    if callable(read):
        data = read(16)
        if isinstance(data, str):
            return data.encode("utf-8")
        return bytes(data or b"")
    fd = _fd_of(handle)
    if fd is None:
        raise OSError("invalid readiness pipe")
    return os.read(fd, 16)


def _shutdown_close(handle: Any) -> None:
    _close_handle(handle)


def handover(
    ln: Any,
    timeout: Any,
    *,
    pipe_factory: Callable[[], tuple[Any, Any]] | None = None,
    start_process: Callable[..., Any] | None = None,
    executable: str | None = None,
    read_ready: Callable[..., Any] | None = None,
    stdout: Any = None,
    stderr: Any = None,
    env: Mapping[str, str] | None = None,
    argv: list[str] | None = None,
) -> Any:
    """Start a successor process with *ln* inherited and wait until it is ready."""
    try:
        listener_file = _listener_file(ln)
    except _NoFileMethod:
        raise HandoverError(f"listener {type(ln).__name__} cannot be inherited") from None
    except Exception as err:
        raise HandoverError(f"dup listener: {err}") from err
    try:
        exe = executable if executable is not None else _default_get_executable()
        if not exe:
            raise OSError("executable path is empty")
    except Exception as err:
        _close_handle(listener_file)
        raise HandoverError(f"resolve executable: {err}") from err
    make_pipe = pipe_factory or os.pipe
    ready_r: Any = -1
    ready_w: Any = -1
    try:
        ready_r, ready_w = make_pipe()
    except Exception as err:
        _close_handle(listener_file)
        raise HandoverError(str(err)) from err

    listen_fd = _fd_of(listener_file)
    if listen_fd is None:
        _close_handle(listener_file)
        _close_handle(ready_r)
        _close_handle(ready_w)
        raise HandoverError(f"listener {type(ln).__name__} cannot be inherited")
    ready_fd = _fd_of(ready_w)
    child_env = without_handover_env(dict(env if env is not None else os.environ))
    child_env[ENV_LISTEN_FD] = str(listen_fd)
    child_env[ENV_READY_FD] = str(ready_fd if ready_fd is not None else ready_w)
    if argv is None:
        child_argv = [exe, *sys.argv[1:]]
    else:
        supplied = list(argv)
        if not supplied:
            child_argv = [exe]
        elif supplied[0].startswith("-"):
            child_argv = [exe, *supplied]
        else:
            child_argv = [exe, *supplied[1:]]
    pass_fds_list = [listen_fd]
    if ready_fd is not None:
        pass_fds_list.append(ready_fd)
    proc: Any = None
    try:
        starter = start_process or _default_start_process
        proc = _invoke_flexible(
            starter,
            (child_argv,),
            {
                "env": child_env,
                "pass_fds": tuple(pass_fds_list),
                "stdout": _stdout() if stdout is None else stdout,
                "stderr": _stderr() if stderr is None else stderr,
            },
        )
    except Exception as err:
        _close_handle(listener_file)
        _close_handle(ready_r)
        _close_handle(ready_w)
        raise HandoverError(f"start successor {exe}: {err}") from err
    _close_handle(ready_w)
    _close_handle(listener_file)

    events: list[tuple[str, str | None]] = []
    event_lock = threading.Lock()
    event_ready = threading.Event()

    def _emit(kind: str, text: str | None = None) -> None:
        with event_lock:
            events.append((kind, text))
            event_ready.set()

    def _ready_reader() -> None:
        try:
            reader = read_ready or _read_ready_fd
            data = _invoke_flexible(reader, (ready_r,), {})
            if isinstance(data, str):
                data = data.encode("utf-8")
            if data:
                _emit("ready", None)
            else:
                _emit("ready", "empty readiness signal")
        except Exception as err:
            _emit("ready", str(err) or "empty readiness signal")

    def _process_waiter() -> None:
        wait = getattr(proc, "wait", None) or getattr(proc, "Wait", None)
        if not callable(wait):
            # A process double without wait() is treated as still running.
            return
        _emit("exited", _wait_process_error(proc))

    ready_thread = threading.Thread(target=_ready_reader, daemon=True)
    ready_thread.start()
    wait_thread = threading.Thread(target=_process_waiter, daemon=True)
    wait_thread.start()

    timeout_seconds = _coerce_seconds(timeout)
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    outcome: tuple[str, str | None] | None = None
    while True:
        with event_lock:
            if events:
                outcome = events.pop(0)
                break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            outcome = ("timeout", None)
            break
        event_ready.wait(min(remaining, 0.05))
        event_ready.clear()
    _close_handle(ready_r)

    if outcome is None:
        outcome = ("timeout", None)
    kind, detail = outcome
    pid = _process_pid(proc)
    if kind == "ready" and detail is None:
        return proc
    if kind == "ready":
        _kill_process(proc)
        raise HandoverError(f"successor pid {pid} did not report ready: {detail}")
    if kind == "exited":
        raise HandoverError(f"successor exited before ready: {detail}")
    _kill_process(proc)
    raise HandoverError(f"successor pid {pid} not ready within {format_go_duration(timeout_seconds)}")


def _file_descriptor(file_obj: Any) -> int | None:
    return _fd_of(file_obj)


def _close_file(handle: Any) -> None:
    _close_handle(handle)


class PredecessorGate:
    """Awaitable gate that opens once the predecessor process has exited."""

    def __init__(
        self,
        ppid_getter: Callable[[], int] | None = None,
        *,
        interval: float = 1.0,
        initial_ppid: int | None = None,
    ) -> None:
        self._getter = ppid_getter or os.getppid
        self.interval = float(interval)
        self.ppid = self._getter() if initial_ppid is None else int(initial_ppid)

    def done(self) -> bool:
        return self._getter() != self.ppid

    def is_set(self) -> bool:
        return self.done()

    async def wait(self, timeout: float | None = None) -> None:
        loop = asyncio.get_running_loop()
        end = None if timeout is None else loop.time() + float(timeout)
        while not self.done():
            delay = self.interval
            if end is not None:
                remaining = end - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                delay = min(delay, remaining)
            await asyncio.sleep(delay)

    def __await__(self) -> Any:
        return self.wait().__await__()


def predecessor_exited(
    ppid_getter: Callable[[], int] | None = None,
    *,
    interval: float = 1.0,
) -> PredecessorGate:
    return PredecessorGate(ppid_getter, interval=interval)


predecessorExited = predecessor_exited


# ---------------------------------------------------------------------------
# Worker HTTP server
# ---------------------------------------------------------------------------


def _engine_active_runs(engine: Any) -> int:
    for name in ("active_run_count", "ActiveRunCount"):
        method = getattr(engine, name, None)
        if callable(method):
            try:
                return int(method())
            except Exception:
                return 0
    for name in ("active_runs", "ActiveRuns"):
        value = getattr(engine, name, None)
        if isinstance(value, int):
            return value
    return 0


def _engine_method(engine: Any, *names: str) -> Callable[..., Any] | None:
    for name in names:
        method = getattr(engine, name, None)
        if callable(method):
            return method
    return None


def worker_handler(engine: Any) -> Any:
    """Build the worker-only HTTP app (health + internal run controls)."""
    from fastapi import FastAPI, Request
    from fastapi.responses import Response

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    def _text(status: int, message: str) -> Response:
        body = message if message.endswith("\n") else message + "\n"
        return Response(
            content=body.encode("utf-8"),
            status_code=int(status),
            headers={
                "content-type": "text/plain; charset=utf-8",
                "x-content-type-options": "nosniff",
            },
        )

    async def health(request: Request) -> Response:
        if request.method != "GET":
            return _text(405, "method not allowed")
        payload = {
            "status": "ok",
            "role": "worker",
            "activeRuns": _engine_active_runs(engine),
        }
        return Response(
            content=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
            status_code=200,
            headers={"content-type": "application/json; charset=utf-8"},
        )

    health.__annotations__ = {"request": Request, "return": Response}
    app.add_api_route(
        "/api/health",
        health,
        methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD"],
    )

    async def _interrupt(request: Request) -> Response:
        token = request.headers.get("X-Agentflow-Control-Token", "")
        method = _engine_method(engine, "handle_run_interrupt", "HandleRunInterrupt")
        if method is None:
            return _text(500, "engine does not support run interrupts")
        run_id = request.path_params.get("id", "")
        result = await _await_maybe(method(token, run_id))
        status, text, payload = _normalize_interrupt_result(result)
        if status == 200 and payload is not None:
            return Response(
                content=(json.dumps(payload, separators=(",", ":")) + "\n").encode("utf-8"),
                status_code=200,
                headers={"content-type": "application/json; charset=utf-8"},
            )
        if text:
            return _text(status, text)
        return Response(content=b"", status_code=int(status))

    _interrupt.__annotations__ = {"request": Request, "return": Response}
    app.add_api_route("/internal/runs/{id}/interrupt", _interrupt, methods=["POST"])

    async def _promote(request: Request) -> Response:
        token = request.headers.get("X-Agentflow-Control-Token", "")
        method = _engine_method(engine, "handle_queued_run_promotion", "HandleQueuedRunPromotion")
        if method is None:
            return _text(500, "engine does not support queued run promotion")
        result = await _await_maybe(method(token))
        status, text = _normalize_promotion_result(result)
        if status == 204:
            return Response(content=b"", status_code=204)
        if text:
            return _text(status, text)
        return Response(content=b"", status_code=int(status))

    _promote.__annotations__ = {"request": Request, "return": Response}
    app.add_api_route("/internal/runs/promote", _promote, methods=["POST"])

    async def _checkpoint(request: Request) -> Response:
        token = request.headers.get("X-Agentflow-Control-Token", "")
        method = _engine_method(engine, "handle_workspace_checkpoint", "HandleWorkspaceCheckpoint")
        if method is None:
            return _text(500, "engine does not support workspace checkpoints")
        raw = await request.body()
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return _text(400, "invalid request")
        try:
            from hhcortex.domain import models

            ws_request = models.RunnerWorkspaceRequest.from_wire(payload)
        except Exception:
            ws_request = payload
        result = await _await_maybe(method(ws_request, token))
        status, body = _normalize_checkpoint_result(result)
        if status == 200:
            if hasattr(body, "to_wire"):
                body = body.to_wire()
            elif hasattr(body, "to_dict"):
                body = body.to_dict()
            if isinstance(body, (dict, list)):
                return Response(
                    content=(json.dumps(body, separators=(",", ":")) + "\n").encode("utf-8"),
                    status_code=200,
                    headers={"content-type": "application/json"},
                )
            if isinstance(body, str):
                return Response(
                    content=body.encode("utf-8"),
                    status_code=200,
                    headers={"content-type": "application/json"},
                )
            return Response(content=b"", status_code=200)
        message = body if isinstance(body, str) else str(body or "")
        if message:
            return _text(status, message)
        return Response(content=b"", status_code=int(status))

    _checkpoint.__annotations__ = {"request": Request, "return": Response}
    app.add_api_route("/internal/workspace-checkpoint", _checkpoint, methods=["POST"])
    return app


workerHandler = worker_handler


def _normalize_interrupt_result(result: Any) -> tuple[int, str, Any]:
    if isinstance(result, tuple):
        if len(result) == 3:
            return int(result[0]), str(result[1] or ""), result[2]
        if len(result) == 2:
            return int(result[0]), str(result[1] or ""), None
    return 200, "", {"interrupted": bool(result)}


def _normalize_promotion_result(result: Any) -> tuple[int, str]:
    if isinstance(result, tuple) and len(result) >= 2:
        return int(result[0]), str(result[1] or "")
    if isinstance(result, int):
        return result, ""
    return 204, ""


def _normalize_checkpoint_result(result: Any) -> tuple[int, Any]:
    if isinstance(result, tuple) and len(result) >= 2:
        return int(result[0]), result[1]
    return 200, result


# ---------------------------------------------------------------------------
# HTTP server wiring
# ---------------------------------------------------------------------------


class WebServer:
    """Bundle of the FastAPI app, domain server, and background controller.

    The object is itself ASGI-callable and unpacks as ``(app, background)``,
    so it can be passed directly to TestClient/uvicorn or used as the
    application/background pair.
    """

    def __init__(self, server: Any, app: Any, background: Any) -> None:
        self.server = server
        self.app = app
        self.background = background

    async def __call__(self, scope: Any, receive: Any, send: Any) -> Any:
        return await self.app(scope, receive, send)

    def __iter__(self) -> Any:
        yield self.app
        yield self.background


def build_server(
    *,
    store: Any = None,
    engine: Any = None,
    sync: Any = None,
    basic_user: str = "",
    basic_pass: str = "",
    notifications: Any = None,
    recovery_gate: Any = None,
    background: Any = None,
    register_routes: bool = True,
    server_factory: Callable[..., Any] | None = None,
    app_factory: Callable[[Any], Any] | None = None,
    **extra: Any,
) -> WebServer:
    try:
        from hhcortex import httpapi
    except ImportError as exc:  # pragma: no cover - package always present
        raise _unavailable("httpapi", exc) from exc
    if background is None:
        background_cls = None
        try:
            from hhcortex.httpapi import inflight

            background_cls = getattr(inflight, "Background", None)
        except ImportError:  # pragma: no cover
            background_cls = None
        if background_cls is not None:
            try:
                background = background_cls(gate=recovery_gate)
            except TypeError:
                background = background_cls()
                background.recovery_gate = recovery_gate
    creator = server_factory or getattr(httpapi, "new_server", None) or getattr(httpapi, "NewServer", None)
    if not callable(creator):
        raise _unavailable("httpapi.new_server")
    kwargs: dict[str, Any] = {
        "store": store,
        "engine": engine,
        "sync": sync,
        "basic_user": basic_user,
        "basic_pass": basic_pass,
        "notifications": notifications,
    }
    kwargs.update(extra)
    if background is not None:
        kwargs.setdefault("background", background)
    server = creator(**kwargs)
    if register_routes:
        try:
            from hhcortex.httpapi import domain_registry
        except ImportError:  # pragma: no cover
            domain_registry = None
        if domain_registry is not None:
            registrar = getattr(domain_registry, "register_all_routes", None)
            if callable(registrar):
                try:
                    registrar(server)
                except Exception:
                    pass
    make_app = app_factory or getattr(httpapi, "create_app", None) or getattr(httpapi, "CreateApp", None)
    app = make_app(server) if callable(make_app) else server
    return WebServer(server=server, app=app, background=background)


buildServer = build_server


# ---------------------------------------------------------------------------
# Lazy collaborators for run()
# ---------------------------------------------------------------------------


def ensure_browser_image(ctx: Any = None) -> Any:
    try:
        from hhcortex.runtime import browser
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("runtime.EnsureBrowserImage", exc) from exc
    func = getattr(browser, "ensure_browser_image", None) or getattr(browser, "EnsureBrowserImage", None)
    if not callable(func):
        raise _unavailable("runtime.EnsureBrowserImage")
    return func(ctx)


ensureBrowserImage = ensure_browser_image


def set_repository_cache_root(root: str) -> None:
    try:
        from hhcortex.runtime import repository_cache
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("runtime.SetRepositoryCacheRoot", exc) from exc
    func = getattr(repository_cache, "set_repository_cache_root", None) or getattr(
        repository_cache, "SetRepositoryCacheRoot", None
    )
    if not callable(func):
        raise _unavailable("runtime.SetRepositoryCacheRoot")
    func(root)


async def open_store(dsn: str) -> Any:
    try:
        from hhcortex import repo
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("repo.Open", exc) from exc
    opener = getattr(repo, "open_store", None) or getattr(repo, "Open", None)
    if not callable(opener):
        raise _unavailable("repo.Open")
    return await _await_maybe(opener(dsn))


def _load_keyring() -> Any:
    from hhcortex import credcrypt

    keyring = credcrypt.from_env()
    return keyring


def _credential_report_method(store: Any, action: str) -> Callable[..., Any] | None:
    if action == "status":
        return _credential_method(store, ("bot_credential_status", "BotCredentialStatus"))
    return _credential_method(store, ("reencrypt_bot_credentials", "ReencryptBotCredentials"))


def _store_storage_log(store: Any, role: str) -> None:
    dialect = getattr(store, "dialect", "") or ""
    if callable(dialect):
        try:
            dialect = dialect()
        except Exception:
            dialect = ""
    info: dict[str, Any] = {}
    for name in ("storage_info", "StorageInfo"):
        method = getattr(store, name, None)
        if callable(method):
            try:
                info = method() or {}
            except Exception:
                info = {}
            break
    if not info:
        try:
            from hhcortex import repo

            func = getattr(repo, "storage_info", None)
            if callable(func):
                info = func(str(dialect or "mysql")) or {}
        except Exception:
            info = {"driver": dialect, "database": True}
    log_line(
        f"storage driver={_go_value(info.get('driver', ''))} "
        f"database={_go_value(info.get('database', False))} role={role}"
    )


def _parse_mysql_dsn(dsn: str) -> tuple[str, str, str]:
    text = (dsn or "").strip()
    if "/" not in text:
        raise ValueError("invalid DSN: missing '/'")
    slash = text.rfind("/")
    prefix, dbname = text[:slash], text[slash + 1 :]
    if "?" in dbname:
        dbname = dbname.split("?", 1)[0]
    net = "tcp"
    addr = "127.0.0.1:3306"
    last_at = prefix.rfind("@")
    if last_at >= 0:
        prefix = prefix[last_at + 1 :]
    if prefix:
        if "(" in prefix and prefix.endswith(")"):
            net = prefix[: prefix.index("(")]
            addr = prefix[prefix.index("(") + 1 : -1]
        else:
            net = prefix
    return net, addr, dbname


def new_engine(store: Any, sandboxes: Any) -> Any:
    try:
        import hhcortex.engine as engine_module
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("engine.New", exc) from exc
    for name in ("New", "new", "new_engine", "create_engine", "Engine"):
        factory = getattr(engine_module, name, None)
        if callable(factory):
            return factory(store, sandboxes)
    raise NotImplementedError(
        "HHCortex engine factory is not available in this Python port; "
        "inject agentflow.new_engine or run API/worker through build_server"
    )


create_engine_instance = new_engine
newEngine = new_engine


def _new_sandbox_manager(root: str, concurrency: int) -> Any:
    try:
        from hhcortex.runtime import sandbox_manager
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("runtime.NewManagerWithLimit", exc) from exc
    factory = getattr(sandbox_manager, "NewManagerWithLimit", None) or getattr(
        sandbox_manager, "new_manager_with_limit", None
    )
    if callable(factory):
        return factory(root, concurrency)
    manager_cls = getattr(sandbox_manager, "Manager", None) or getattr(sandbox_manager, "SandboxManager", None)
    if manager_cls is not None:
        return manager_cls(root, concurrency)
    raise _unavailable("runtime.NewManagerWithLimit")


def _call_optional(target: Any, snake: str, camel: str, *args: Any, **kwargs: Any) -> Any:
    method = _engine_method(target, snake, camel)
    if method is None:
        return None
    return _call_async(method, *args, **kwargs)


async def _await_optional(target: Any, snake: str, camel: str, *args: Any, **kwargs: Any) -> Any:
    method = _engine_method(target, snake, camel)
    if method is None:
        return None
    value = method(*args, **kwargs)
    # Background starters return asyncio.Task objects on purpose; awaiting one
    # would block startup forever. Only await real coroutine methods.
    if inspect.iscoroutine(value):
        return await value
    return value


def _attach_preview_store(engine: Any, store: Any) -> None:
    try:
        from hhcortex import preview
    except ImportError as exc:  # pragma: no cover
        raise _unavailable("preview", exc) from exc
    if hasattr(preview, "load_config"):
        cfg = preview.load_config()
    elif hasattr(preview, "LoadConfig"):
        cfg = preview.LoadConfig()
    else:
        cfg = preview.Config()
    service = preview.NewService(store, preview.NewDBStore(store), cfg)
    setter = _engine_method(engine, "set_preview", "SetPreview")
    if callable(setter):
        setter(service)
    public_host = getattr(cfg, "public_host", "") or ""
    public_scheme = getattr(cfg, "public_scheme", "") or ""
    if public_host:
        log_line(f"preview gateway path=/preview/{{token}}/ public={public_scheme}://{public_host}")
    else:
        log_line("preview gateway path=/preview/{token}/")


def _log_platform_mcp(endpoints: Any) -> None:
    platform_base = getattr(endpoints, "platform_base", "") or ""
    if platform_base == "":
        log_line(
            "platform MCP / knowledge proxy: no sandbox-reachable platform URL; "
            "cloud runs skip them (set AGENTFLOW_PLATFORM_MCP_URL)"
        )
    else:
        log_line(f"platform MCP / knowledge proxy base={platform_base}")


# ---------------------------------------------------------------------------
# Signal context and graceful shutdown helpers
# ---------------------------------------------------------------------------


class CancelContext:
    """Lightweight cancel scope used for claim loops and shutdown."""

    def __init__(self) -> None:
        self._event = threading.Event()

    def cancel(self) -> None:
        self._event.set()

    def cancelled(self) -> bool:
        return self._event.is_set()

    def is_set(self) -> bool:
        return self._event.is_set()

    def done(self) -> bool:
        return self._event.is_set()

    def err(self) -> BaseException | None:
        if self._event.is_set():
            return CONTEXT_CANCELED
        return None


class SignalCancelContext(CancelContext):
    """CancelContext wired to process SIGINT/SIGTERM (for CLI admin/browser)."""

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
            with contextlib.suppress(ValueError, OSError):
                signal_module.signal(signum, handler)
        self._previous.clear()

    def __enter__(self) -> Self:
        self.install()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.restore()


async def _serve_uvicorn(
    app: Any,
    listener: Any,
    *,
    tls_cert: str = "",
    tls_key: str = "",
    stop_event: asyncio.Event | None = None,
    shutdown_timeout: float = 10.0,
) -> None:
    try:
        import uvicorn
    except ImportError as exc:  # pragma: no cover - uvicorn in dependencies
        raise _unavailable("uvicorn", exc) from exc
    config_kwargs: dict[str, Any] = {
        "app": app,
        "log_level": "warning",
        "lifespan": "off",
    }
    if tls_cert and tls_key:
        config_kwargs["ssl_certfile"] = tls_cert
        config_kwargs["ssl_keyfile"] = tls_key
    config = uvicorn.Config(**config_kwargs)
    server = uvicorn.Server(config)
    sockets = [listener] if listener is not None and hasattr(listener, "getsockname") else None
    task = asyncio.create_task(server.serve(sockets=sockets))
    if stop_event is not None:
        await stop_event.wait()
        server.should_exit = True
        with contextlib.suppress(Exception):
            await asyncio.wait_for(task, timeout=shutdown_timeout)
    else:
        await task


async def serve_http(
    app: Any,
    listener: Any,
    *,
    tls_cert: str = "",
    tls_key: str = "",
    stop_event: asyncio.Event | None = None,
) -> None:
    await _serve_uvicorn(
        app,
        listener,
        tls_cert=tls_cert,
        tls_key=tls_key,
        stop_event=stop_event,
    )


serveHTTP = serve_http


async def _background_wait_inflight(background: Any, timeout: float) -> None:
    if background is None:
        return
    waiter = getattr(background, "wait_inflight", None) or getattr(background, "WaitInflight", None)
    if not callable(waiter):
        return
    result = waiter(timeout)
    if inspect.isawaitable(result):
        await asyncio.wait_for(result, timeout=max(timeout, 0.001) + 0.05)


async def shutdown_services(
    *,
    role: str,
    engine: Any,
    background: Any,
    sync_svc: Any,
    stop_cli_updates: Callable[[], None],
    stop_claim: Callable[[], None],
    drain_timeout: float | None = None,
    store: Any = None,
    http_stopper: Callable[[], None] | None = None,
    agent_tool_stopper: Callable[[], None] | None = None,
    notify: Callable[[str], None] | None = None,
) -> None:
    """Drain local work, then stop HTTP, background tasks and storage."""
    log = notify or log_line
    stop_claim()
    if background is not None:
        for name in ("stop_claiming", "StopClaiming"):
            method = getattr(background, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    method()
                break
    if sync_svc is not None:
        for name in ("stop_mr_state_sync", "StopMRStateSync"):
            method = getattr(sync_svc, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    await _await_maybe(method())
                break
        for name in ("stop_auto_sync", "StopAutoSync"):
            method = getattr(sync_svc, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    await _await_maybe(method())
                break
    with contextlib.suppress(Exception):
        stop_cli_updates()
    timeout = resolve_drain_timeout() if drain_timeout is None else float(drain_timeout)

    drain_method = _engine_method(engine, "drain", "Drain")
    if callable(drain_method):
        try:
            result = drain_method(timeout)
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=max(timeout, 0.001))
            log("all local runs drained")
        except Exception as err:
            log(f"drain timeout with {_engine_active_runs(engine)} active run(s): {err}")
    else:
        log("all local runs drained")

    if background is not None:
        count = 0
        for name in ("inflight", "Inflight"):
            method = getattr(background, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    count = int(method())
                break
        if count > 0:
            log(
                f"waiting up to {format_go_duration(timeout)} for {count} in-process task(s) "
                "(conversations, clarifications, follow-ups, handoffs)"
            )
        try:
            await _background_wait_inflight(background, timeout)
            log("all in-process tasks drained")
        except Exception as err:
            remaining_count = count
            for name in ("inflight", "Inflight"):
                method = getattr(background, name, None)
                if callable(method):
                    with contextlib.suppress(Exception):
                        remaining_count = int(method())
                    break
            log(f"drain timeout with {remaining_count} in-process task(s): {err}")

    if http_stopper is not None:
        with contextlib.suppress(Exception):
            result = http_stopper()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=10.0)
    if background is not None:
        for name in ("stop", "Stop"):
            method = getattr(background, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    result = method()
                    if inspect.isawaitable(result):
                        await _await_maybe(result)
                break
    if agent_tool_stopper is not None:
        with contextlib.suppress(Exception):
            result = agent_tool_stopper()
            if inspect.isawaitable(result):
                await asyncio.wait_for(result, timeout=10.0)
    if store is not None:
        for name in ("close", "Close"):
            method = getattr(store, name, None)
            if callable(method):
                with contextlib.suppress(Exception):
                    await _await_maybe(method())
                break


def _signal_display_name(signum: int) -> str:
    if signum == getattr(signal_module, "SIGHUP", None):
        return "hangup"
    if signum == getattr(signal_module, "SIGINT", None):
        return "interrupt"
    if signum == getattr(signal_module, "SIGTERM", None):
        return "terminated"
    try:
        return signal_module.Signals(signum).name
    except Exception:
        return str(signum)


async def run_async(
    options: AgentflowOptions,
    *,
    serve: Callable[..., Any] | None = None,
    build_server_fn: Callable[..., WebServer] | None = None,
    engine_factory: Callable[[Any, Any], Any] | None = None,
    open_store_fn: Callable[[str], Any] | None = None,
    load_endpoints_fn: Callable[[str, str], Any] | None = None,
    listen_fn: Callable[..., Any] | None = None,
    browser_image_fn: Callable[[Any], Any] | None = None,
) -> int:
    """Run the API, worker or combined service loop."""
    role = resolve_role(options.role)
    root = resolve_workspace_root(options.workspaces)
    try:
        set_repository_cache_root(root)
    except Exception as err:
        log_line(f"repository cache disabled: {err}")
    dsn = (options.mysql_dsn or "").strip()
    if dsn == "":
        dsn = (os.environ.get("AGENTFLOW_MYSQL_DSN", "") or "").strip()
    store: Any = None
    try:
        opener = open_store_fn or open_store
        try:
            store = await _await_maybe(opener(dsn))
        except Exception as err:
            log_fatal(err)
            return 1
        try:
            keyring = _load_keyring()
        except Exception as err:
            log_fatal(err)
            return 1
        setter = getattr(store, "set_credential_keyring", None) or getattr(store, "SetCredentialKeyring", None)
        if callable(setter):
            setter(keyring)
        if options.credential_action != "":
            try:
                await _run_credential_action_async(store, options.credential_action, None)
            except Exception as err:
                log_fatal(err)
                return 1
            return 0
        if keyring is None or not keyring:
            try:
                from hhcortex import credcrypt

                env_keys = getattr(credcrypt, "ENV_KEYS", "AGENTFLOW_CREDENTIAL_KEYS")
            except ImportError:  # pragma: no cover
                env_keys = "AGENTFLOW_CREDENTIAL_KEYS"
            log_line(
                f"{env_keys} is not set: stored plaintext Bot secrets stay readable, "
                "saving a new secret returns credential_key_missing"
            )
        else:
            kid_method = getattr(keyring, "current_kid", None) or getattr(keyring, "CurrentKID", None)
            kid = kid_method() if callable(kid_method) else ""
            log_line(f"bot credential keyring current_kid={kid}")
        _store_storage_log(store, role)
        try:
            dsn_net, dsn_addr, dsn_db = _parse_mysql_dsn(dsn)
        except Exception as err:
            log_fatal(err)
            return 1
        try:
            sandboxes = _new_sandbox_manager(root, options.worker_concurrency)
            configure_cache = getattr(sandboxes, "configure_docker_image_cache", None) or getattr(
                sandboxes, "ConfigureDockerImageCache", None
            )
            if callable(configure_cache):
                configure_cache(f"{dsn_net}\x00{dsn_addr}\x00{dsn_db}")
        except Exception as err:
            log_fatal(err)
            return 1
        factory = engine_factory or new_engine
        try:
            engine = factory(store, sandboxes)
        except Exception as err:
            log_fatal(err)
            return 1
        host = socket.gethostname()
        instance_id = (os.environ.get("AGENTFLOW_INSTANCE_ID", "") or "").strip()
        if instance_id == "":
            instance_id = f"{role}-{host}-{os.getpid()}"
        lease_ttl = DEFAULT_RUN_LEASE_TTL
        raw_lease = (os.environ.get("AGENTFLOW_RUN_LEASE_TTL", "") or "").strip()
        if raw_lease != "":
            parsed = parse_go_duration(raw_lease)
            if parsed is None or parsed <= 0:
                log_fatal(f"invalid AGENTFLOW_RUN_LEASE_TTL {_go_quote(raw_lease)}")
                return 1
            lease_ttl = parsed
        execute_runs = role != "api"
        if role == "all":
            raw_exec = (os.environ.get("AGENTFLOW_EXECUTE_RUNS", "") or "").strip()
            if raw_exec != "":
                try:
                    execute_runs = _parse_go_bool(raw_exec)
                except ValueError:
                    log_fatal(f"invalid AGENTFLOW_EXECUTE_RUNS {_go_quote(raw_exec)}")
                    return 1
        await _await_optional(engine, "configure_execution", "ConfigureExecution", instance_id, host, lease_ttl, execute_runs)
        try:
            from hhcortex.engine import cloud_pool

            projects = getattr(cloud_pool, "parse_cloud_runner_projects", lambda raw: [] )(
                os.environ.get("AGENTFLOW_CLOUD_RUNNER_PROJECTS", "")
            )
            pool = cloud_pool.CloudRunnerPool(
                label=os.environ.get("AGENTFLOW_CLOUD_RUNNER_LABEL", ""),
                projects=projects,
                required=(os.environ.get("AGENTFLOW_LOCAL_EXECUTION", "") or "").strip().lower() == "false",
            )
            await _await_optional(engine, "configure_cloud_runner_pool", "ConfigureCloudRunnerPool", pool)
        except ImportError:
            pass
        _attach_preview_store(engine, store)
        log_line(
            f"engine instance={instance_id} role={role} execute_runs={_go_bool(execute_runs)} "
            f"run_lease_ttl={format_go_duration(lease_ttl)}"
        )
        claim_ctx = CancelContext()
        endpoints_loader = load_endpoints_fn
        if endpoints_loader is None:
            try:
                from hhcortex import config as config_module

                endpoints_loader = config_module.load_endpoints
            except ImportError as err:  # pragma: no cover
                log_fatal(err)
                return 1
        try:
            endpoints = endpoints_loader(role, (options.addr or "").strip())
            config_module = None
            try:
                from hhcortex import config as config_module
            except ImportError:  # pragma: no cover
                pass
            if config_module is not None and hasattr(config_module, "set_current"):
                config_module.set_current(endpoints)
        except Exception as err:
            log_fatal(err)
            return 1
        await _await_optional(
            engine,
            "configure_platform_mcp",
            "ConfigurePlatformMCP",
            getattr(endpoints, "platform_base", ""),
            getattr(endpoints, "platform_mcp_token", ""),
        )
        _log_platform_mcp(endpoints)
        try:
            ln, inherited = (
                listen_fn(endpoints.listen_addr)
                if listen_fn is not None
                else listen_main(endpoints.listen_addr)
            )
        except Exception as err:
            log_fatal(err)
            return 1
        serve_app: Any = None
        background: Any = None
        sync_svc: Any = None
        schedule_svc: Any = None
        agent_tool_app: Any = None
        agent_tool_ln: Any = None
        agent_tool_task: asyncio.Task[Any] | None = None
        ready_status = "serving"
        if role == "worker":
            try:
                from hhcortex.httpapi.assistant_sop_sandbox import configure_worker_sop_helpers

                configure_worker_sop_helpers(store, engine)
            except Exception:
                pass
            try:
                from hhcortex.engine.run_control import ControlConfig

                await _await_optional(
                    engine,
                    "configure_control",
                    "ConfigureControl",
                    ControlConfig(
                        role=role,
                        url=getattr(endpoints, "control_url", ""),
                        token=getattr(endpoints, "control_token", ""),
                        api_url=getattr(endpoints, "api_base", ""),
                    ),
                )
            except ImportError:
                pass
            await _await_optional(engine, "start_instance_heartbeat", "StartInstanceHeartbeat", claim_ctx)
            serve_app = worker_handler(engine)
        else:
            ready_status = HANDOVER_STATUS
            agent_tool_addr = "127.0.0.1:0"
            try:
                agent_tool_ln = _default_tcp_listen("127.0.0.1:0")
                agent_tool_addr = _listener_address(agent_tool_ln)
            except Exception as err:
                log_fatal(err)
                return 1
            gateway_base = "http://" + agent_tool_addr
            try:
                from hhcortex import config as config_module

                endpoints = config_module.with_private_agent_tool_gateway(endpoints, gateway_base)
                config_module.set_current(endpoints)
            except Exception:
                pass
            log_line(f"agent tool gateway={getattr(endpoints, 'agent_tool_gateway', gateway_base)}")
            try:
                from hhcortex.engine.run_control import ControlConfig

                await _await_optional(
                    engine,
                    "configure_control",
                    "ConfigureControl",
                    ControlConfig(
                        token=getattr(endpoints, "control_token", ""),
                        fallback_url=getattr(endpoints, "worker_fallback_url", ""),
                        api_url=getattr(endpoints, "api_base", ""),
                    ),
                )
            except ImportError:
                pass
            try:
                from hhcortex.domain import models as domain_models
                from hhcortex.tracker import Service as TrackerService

                sync_svc = TrackerService()
                token = options.mcp_token or os.environ.get("AGENTFLOW_MCP_TOKEN", "")
                if token:
                    sync_svc.set_auth_token(token)
                sync_cfg = domain_models.SyncConfig()
                catalog = getattr(store, "catalog", None)
                sync_getter = getattr(catalog, "sync_config", None) if catalog is not None else None
                if callable(sync_getter):
                    sync_cfg = await _await_maybe(sync_getter()) or sync_cfg
                await _await_maybe(sync_svc.configure_with_store(sync_cfg, store))
                if getattr(sync_cfg, "auto_sync_enabled", False):
                    sync_svc.start_auto_sync(store)
                sync_svc.start_mr_state_sync(store)
            except Exception as err:
                log_line(f"tracker service: {err}")
                sync_svc = None
            notifications: Any = None
            try:
                from hhcortex.notification import Service as NotificationService

                notifications = NotificationService(store)
            except Exception:
                notifications = None
            gate = None
            if inherited:
                log_line(
                    f"taking over listener {_listener_address(ln)} from pid {os.getppid()}; "
                    "startup recovery waits for it to exit"
                )
                gate = predecessor_exited()
            try:
                from hhcortex import schedule as schedule_module
                from hhcortex.httpapi import auth_context as _schedule_auth

                if _schedule_auth.scheduler_enabled():

                    async def _dispatch_scheduled(job: Any, issue: Any, trigger_origin: str) -> str:
                        from hhcortex.domain.workflow import schedule_job_resolve_workflow
                        from hhcortex.httpapi import dispatch as dispatch_module

                        workflow_id = schedule_job_resolve_workflow(job, issue)
                        result = await dispatch_module.dispatch_issue(
                            getattr(issue, "id", ""),
                            workflow_id=workflow_id,
                            schedule_job_id=getattr(job, "id", ""),
                            trigger_origin=trigger_origin,
                            language=getattr(job, "language", ""),
                            store=store,
                            engine=engine,
                        )
                        if isinstance(result, dict):
                            return str(result.get("runId", "") or result.get("run_id", "") or "")
                        return str(getattr(result, "run_id", "") or "")

                    schedule_svc = schedule_module.Service(store, sync_svc, _dispatch_scheduled)
                    schedule_svc.start_after(gate)
                    log_line("schedule service started")
            except Exception as err:
                log_line(f"schedule service: {err}")
                schedule_svc = None
            builder = build_server_fn or build_server
            try:
                web = builder(
                    store=store,
                    engine=engine,
                    sync=sync_svc,
                    schedule=schedule_svc,
                    basic_user=options.basic_user,
                    basic_pass=options.basic_pass,
                    notifications=notifications,
                    recovery_gate=gate,
                )
                if isinstance(web, tuple):
                    serve_app, background = web[0], web[1]
                else:
                    serve_app = getattr(web, "app", web)
                    background = getattr(web, "background", None)
            except Exception as err:
                log_fatal(err)
                return 1
            if notifications is not None:
                for name in ("start", "Start"):
                    method = getattr(notifications, name, None)
                    if callable(method):
                        try:
                            await _await_maybe(method(claim_ctx))
                        except Exception as err:
                            log_line(f"notifications: {err}")
                        break
            try:
                from hhcortex.httpapi.inflight import AgentToolHandler

                agent_tool_app = AgentToolHandler(serve_app)
            except Exception:
                agent_tool_app = serve_app
        await _await_optional(engine, "start_maintenance", "StartMaintenance", claim_ctx)
        if execute_runs:
            await _await_optional(engine, "start_claim_loop", "StartClaimLoop", claim_ctx)
        stop_cli_updates = start_managed_cli_updates(claim_ctx, role, execute_runs)
        handed_over = False
        shutdown_started = False
        shutdown_trigger = asyncio.Event()
        http_stop = asyncio.Event()
        agent_stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        serve_call = serve or serve_http
        tls_enabled = role != "worker" and options.tls_cert != "" and options.tls_key != ""
        display_addr = getattr(endpoints, "listen_addr", "") or ""
        if display_addr.startswith(":"):
            display_addr = "localhost" + display_addr
        if agent_tool_app is not None and agent_tool_ln is not None:
            async def _run_agent_tool() -> None:
                try:
                    await serve_call(
                        agent_tool_app,
                        agent_tool_ln,
                        stop_event=agent_stop,
                    )
                except Exception as err:
                    if not handed_over:
                        log_line(f"agent tool gateway: {err}")

            agent_tool_task = asyncio.create_task(_run_agent_tool())

        async def _shutdown() -> None:
            if schedule_svc is not None:
                with contextlib.suppress(Exception):
                    schedule_svc.stop()
            await shutdown_services(
                role=role,
                engine=engine,
                background=background,
                sync_svc=sync_svc,
                stop_cli_updates=stop_cli_updates,
                stop_claim=claim_ctx.cancel,
                store=store,
                http_stopper=http_stop.set,
                agent_tool_stopper=agent_stop.set,
            )
            shutdown_trigger.set()

        def _on_signal(signum: int) -> None:
            nonlocal handed_over, shutdown_started
            name = _signal_display_name(signum)
            if shutdown_started:
                log_line(f"ignoring {name} while draining")
                return
            if signum == getattr(signal_module, "SIGHUP", None) and role != "worker":
                log_line(f"{name}: handing listener {_listener_address(ln)} over to a new process...")

                async def _do_handover() -> None:
                    nonlocal handed_over, shutdown_started
                    try:
                        successor = await asyncio.to_thread(handover, ln, HANDOVER_READY_TIMEOUT)
                    except Exception as err:
                        log_line(f"handover failed, this process keeps serving: {err}")
                        return
                    handed_over = True
                    shutdown_started = True
                    with contextlib.suppress(Exception):
                        close = getattr(ln, "close", None) or getattr(ln, "Close", None)
                        if callable(close):
                            close()
                    if background is not None:
                        for n in ("handed_over_event", "HandedOver"):
                            method = getattr(background, n, None)
                            if callable(method):
                                with contextlib.suppress(Exception):
                                    method()
                                break
                    log_line(
                        f"handover complete: pid {_process_pid(successor)} serves new requests; "
                        "draining in-flight work"
                    )
                    await _shutdown()

                loop.create_task(_do_handover())
                return
            shutdown_started = True
            log_line(
                f"shutting down {role} on {name}: stop claiming, drain local work, then stop HTTP..."
            )
            loop.create_task(_shutdown())

        installed_signals: list[int] = []
        for signame in ("SIGINT", "SIGTERM") + (() if role == "worker" else ("SIGHUP",)):
            signum = getattr(signal_module, signame, None)
            if signum is None:
                continue
            try:
                loop.add_signal_handler(signum, _on_signal, signum)
                installed_signals.append(signum)
            except (NotImplementedError, RuntimeError, ValueError):
                pass
        scheme = "https" if tls_enabled else "http"
        log_line(f"HHCortex {role} listening on {scheme}://{display_addr}")
        signal_ready(ready_status)
        serve_error: BaseException | None = None

        async def _run_serve() -> None:
            nonlocal serve_error
            try:
                kwargs: dict[str, Any] = {"stop_event": http_stop}
                if tls_enabled:
                    kwargs["tls_cert"] = options.tls_cert
                    kwargs["tls_key"] = options.tls_key
                await _await_maybe(serve_call(serve_app, ln, **kwargs))
            except Exception as err:
                serve_error = err

        serve_task = asyncio.create_task(_run_serve())
        await shutdown_trigger.wait()
        with contextlib.suppress(Exception):
            await asyncio.wait_for(serve_task, timeout=10.0)
        if agent_tool_task is not None:
            agent_stop.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(agent_tool_task, timeout=10.0)
        for signum in installed_signals:
            with contextlib.suppress(Exception):
                loop.remove_signal_handler(signum)
        if serve_error is not None and not handed_over:
            log_fatal(serve_error)
            return 1
        return 0
    finally:
        if store is not None and options.credential_action != "":
            for name in ("close", "Close"):
                method = getattr(store, name, None)
                if callable(method):
                    with contextlib.suppress(Exception):
                        await _await_maybe(method())
                    break


def run(options: AgentflowOptions, **kwargs: Any) -> int:
    """Synchronous wrapper around :func:`run_async`."""
    return _run_coroutine(run_async(options, **kwargs))


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def _report_browser_image_result(result: Any) -> tuple[str, BaseException | None]:
    if isinstance(result, tuple):
        if len(result) >= 2:
            image, err = result[0], result[1]
            return str(image or ""), err
        if len(result) == 1:
            return str(result[0] or ""), None
    return str(result or ""), None


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    try:
        handled = _call_async(run_mcp_call_cli, args)
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(err)
        return 1
    if handled:
        return 0
    try:
        helper_code = run_git_helper_cli(args)
    except SystemExit as exc:
        return _exit_code(exc.code)
    except Exception as err:
        log_fatal(err)
        return 1
    if helper_code is not None:
        return int(helper_code)

    try:
        options = parse_flags(args)
    except FlagHelp:
        print(agentflow_flagset().usage_text(), file=_stderr(), end="")
        return 0
    except FlagParseError as err:
        print(str(err), file=_stderr())
        print(agentflow_flagset().usage_text(), file=_stderr(), end="")
        return 2

    load_dotenv()

    if options.browser_image:
        ctx = SignalCancelContext()
        ctx.install()
        try:
            result = _call_async(ensure_browser_image, ctx)
            image, err = _report_browser_image_result(result)
        except Exception as exc:
            image, err = "", exc
        finally:
            ctx.restore()
        if err is not None:
            log_fatal(err)
            return 1
        print(image)
        return 0

    if (
        os.environ.get("AGENTFLOW_SESSION_SECRET", "") == ""
        and options.cli_action == ""
        and options.credential_action == ""
    ):
        log_fatal("AGENTFLOW_SESSION_SECRET is required; generate with openssl rand -hex 32")
        return 1
    auth_required_defaulted = False
    if os.environ.get("AGENTFLOW_AUTH_REQUIRED", "") == "":
        os.environ["AGENTFLOW_AUTH_REQUIRED"] = "true"
        auth_required_defaulted = True

    try:
        if options.cli_action != "" or options.cli_provider != "":
            if options.args:
                log_fatal("CLI administration does not accept positional arguments")
                return 1
            ctx = SignalCancelContext()
            ctx.install()
            try:
                run_cli(ctx, options.cli_action, options.cli_provider, options.cli_timeout, _stdout())
            except Exception as err:
                log_fatal(err)
                return 1
            finally:
                ctx.restore()
            return 0

        try:
            return run(options)
        except SystemExit as exc:
            return _exit_code(exc.code)
        except Exception as err:
            log_fatal(err)
            return 1
    finally:
        if auth_required_defaulted:
            os.environ.pop("AGENTFLOW_AUTH_REQUIRED", None)


__all__ = [
    "CONTEXT_CANCELED",
    "CONTEXT_DEADLINE_EXCEEDED",
    "DEFAULT_CLI_TIMEOUT",
    "DEFAULT_DRAIN_TIMEOUT",
    "DEFAULT_RUN_LEASE_TTL",
    "ENV_LISTEN_FD",
    "ENV_READY_FD",
    "HANDOVER_READY_TIMEOUT",
    "HANDOVER_STATUS",
    "AgentflowOptions",
    "CancelContext",
    "ContextCanceled",
    "ContextDeadlineExceeded",
    "FlagDef",
    "FlagHelp",
    "FlagParseError",
    "FlagSet",
    "HandoverError",
    "ParsedFlags",
    "PredecessorGate",
    "SignalCancelContext",
    "WebServer",
    "agentflow_flagset",
    "apply_dotenv_text",
    "buildServer",
    "build_server",
    "contextCanceled",
    "contextDeadlineExceeded",
    "ctx_cancelled",
    "ensureBrowserImage",
    "ensure_browser_image",
    "envListenFD",
    "envReadyFD",
    "formatGoDuration",
    "format_go_duration",
    "handover",
    "handoverReadyTimeout",
    "handoverStatus",
    "inheritedListener",
    "inherited_listener",
    "listenMain",
    "listen_main",
    "loadDotEnv",
    "load_dotenv",
    "log_fatal",
    "log_line",
    "main",
    "newEngine",
    "new_engine",
    "open_store",
    "parseFlags",
    "parseGoDuration",
    "parse_flags",
    "parse_go_duration",
    "predecessorExited",
    "predecessor_exited",
    "resolveDrainTimeout",
    "resolveRole",
    "resolveWorkspaceRoot",
    "resolve_drain_timeout",
    "resolve_role",
    "resolve_workspace_root",
    "run",
    "runCLI",
    "runCredentialAction",
    "runGitHelperCLI",
    "runMCPCallCLI",
    "run_async",
    "run_cli",
    "run_cli_async",
    "run_credential_action",
    "run_git_helper_cli",
    "run_mcp_call_cli",
    "sdNotify",
    "sd_notify",
    "serveHTTP",
    "serve_http",
    "set_repository_cache_root",
    "shutdown_services",
    "signalReady",
    "signal_ready",
    "startManagedCLIUpdates",
    "start_managed_cli_updates",
    "withoutHandoverEnv",
    "without_handover_env",
    "workerHandler",
    "worker_handler",
]