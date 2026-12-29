"""Run and inject `agentflow mcp` helper commands."""

from __future__ import annotations

import asyncio
import json
import os
import posixpath
import re
import stat
import sys
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, TextIO

from hhcortex.domain.models import MCPServerDefinition

from .mcp_credentials import MCP_AUTH_CREDENTIAL
from .mcp_provision import (
    managed_mcp_process_runtime,
    mcp_runtime_working_directory,
    prepare_mcp_servers_for_driver,
)

MCP_CALL_CONFIG_ENV = "AGENTFLOW_MCP_CONFIG"
MCP_CALL_BIN_ENV = "AGENTFLOW_BIN"

LOCAL_MCP_CALL_PREAMBLE = """agentflow() {
  if [ -z "${AGENTFLOW_BIN-}" ] || [ ! -x "$AGENTFLOW_BIN" ]; then
    echo "agentflow: mcp helper is not available in this sandbox" >&2
    return 127
  fi
  command "$AGENTFLOW_BIN" "$@"
}
"""

ISOLATED_MCP_CALL_PREAMBLE = """if [ -n "${AGENTFLOW_BIN-}" ] && [ -x "$AGENTFLOW_BIN" ]; then
  PATH="$(dirname "$AGENTFLOW_BIN"):$PATH"
  export PATH
fi
"""

MCP_CALL_USAGE = """用法:
  agentflow mcp call <server> <tool> [json-args]
  agentflow mcp tools <server>
  agentflow mcp list"""

_SECRET_PLACEHOLDER = re.compile(r"\$\{secret:([^}]+)\}")


def _go_json_dumps(value: Any) -> str:
    from hhcortex.mcpclient import go_json_dumps

    return go_json_dumps(value)


def _go_json_indent(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, indent=2, separators=(",", ": "))
    return (
        text.replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def resolve_secret_string(value: str) -> tuple[str, bool]:
    if "${secret:" not in value:
        return value, True
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        actual = (os.environ.get(match.group(1)) or "").strip()
        if actual == "":
            missing = True
            return ""
        return actual

    resolved = _SECRET_PLACEHOLDER.sub(replace, value)
    if missing or "${secret:" in resolved:
        return "", False
    return resolved, True


def resolve_map(values: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (values or {}).items():
        resolved, ok = resolve_secret_string(value or "")
        if not ok:
            continue
        out[key] = resolved
    return out


@dataclass
class MCPCallConfigFile:
    servers: list[MCPCallServer] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        return {"servers": [server.to_wire() for server in self.servers]}

    @classmethod
    def from_wire(cls, data: Any) -> MCPCallConfigFile:
        if not isinstance(data, dict):
            raise ValueError(f"cannot unmarshal {type(data).__name__} into Go value of type MCPCallConfigFile")
        raw_servers = data.get("servers")
        if raw_servers is None:
            raw_servers = []
        if not isinstance(raw_servers, list):
            raise ValueError("cannot unmarshal into []mcpCallServer")
        return cls(servers=[MCPCallServer.from_wire(item) for item in raw_servers])


@dataclass
class MCPCallServer:
    id: str = ""
    name: str = ""
    market_id: str = ""
    url: str = ""
    command: str = ""
    args: list[str] = field(default_factory=list)
    cwd: str = ""
    environment: dict[str, str] = field(default_factory=dict)
    transport: str = ""
    auth_type: str = ""
    credential_kind: str = ""
    headers: dict[str, str] = field(default_factory=dict)
    timeout_sec: int = 0
    aliases: list[str] = field(default_factory=list)

    def to_wire(self) -> dict[str, Any]:
        out: dict[str, Any] = {"id": self.id, "name": self.name}
        if self.market_id != "":
            out["marketId"] = self.market_id
        out["url"] = self.url
        if self.command != "":
            out["command"] = self.command
        if self.args:
            out["args"] = list(self.args)
        if self.cwd != "":
            out["cwd"] = self.cwd
        if self.environment:
            out["environment"] = dict(self.environment)
        out["transport"] = self.transport
        if self.auth_type != "":
            out["authType"] = self.auth_type
        if self.credential_kind != "":
            out["credentialKind"] = self.credential_kind
        if self.headers:
            out["headers"] = dict(self.headers)
        if self.timeout_sec != 0:
            out["timeoutSec"] = self.timeout_sec
        if self.aliases:
            out["aliases"] = list(self.aliases)
        return out

    @classmethod
    def from_wire(cls, data: Any) -> MCPCallServer:
        if not isinstance(data, dict):
            raise ValueError(f"cannot unmarshal {type(data).__name__} into Go value of type mcpCallServer")
        data = {str(k): v for k, v in data.items()}

        def text(key: str) -> str:
            value = data.get(key)
            if isinstance(value, str):
                return value
            return ""

        def text_map(key: str) -> dict[str, str]:
            value = data.get(key)
            if isinstance(value, dict):
                return {str(k): str(v) for k, v in value.items()}
            return {}

        def str_list(key: str) -> list[str]:
            value = data.get(key)
            if isinstance(value, list):
                return [str(v) for v in value]
            return []

        timeout = data.get("timeoutSec")
        return cls(
            id=text("id"),
            name=text("name"),
            market_id=text("marketId"),
            url=text("url"),
            command=text("command"),
            args=str_list("args"),
            cwd=text("cwd"),
            environment=text_map("environment"),
            transport=text("transport"),
            auth_type=text("authType"),
            credential_kind=text("credentialKind"),
            headers=text_map("headers"),
            timeout_sec=int(timeout) if isinstance(timeout, (int, float)) else 0,
            aliases=str_list("aliases"),
        )


def mcp_call_host_dir(workspace: str) -> str:
    return os.path.join(workspace, ".agentflow", "runtime")


def mcp_call_guest_path(rel: str) -> str:
    return posixpath.join("/workspace", ".agentflow", "runtime", rel)


def _driver(sandbox: Any) -> str:
    if sandbox is None:
        return "local"
    method = getattr(sandbox, "driver", None)
    if callable(method):
        try:
            value = str(method() or "").strip()
            if value:
                return value
        except Exception:
            pass
    elif isinstance(method, str) and method.strip():
        return method.strip()
    return "local"


def _os_executable() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    if sys.argv and sys.argv[0]:
        return os.path.abspath(sys.argv[0])
    return sys.executable


def _ensure_control_directory(workspace: str, *elements: str) -> str:
    for element in elements:
        if element in ("", ".", "..") or os.path.basename(element) != element:
            raise ValueError(f'invalid AgentFlow control path segment "{element}"')
    base = os.path.abspath(workspace)
    current = os.path.join(base, ".agentflow")
    try:
        info = os.lstat(current)
    except FileNotFoundError:
        os.makedirs(base, mode=0o700, exist_ok=True)
        try:
            os.mkdir(current, 0o700)
        except FileExistsError:
            info = os.lstat(current)
        else:
            info = None
    if info is not None:
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError("workspace path is a symlink: .agentflow")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {current}")
    for element in elements:
        current = os.path.join(current, element)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:
                info = os.lstat(current)
            else:
                continue
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"workspace path is a symlink: {element}")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {current}")
    return current


def mcp_call_wrapper_script(helper_path: str, fallback: str) -> str:
    out: list[str] = ["#!/bin/sh\n"]
    if (helper_path or "").strip() != "":
        out.append("if [ -x " + _shell_single_quote(helper_path) + " ]; then\n")
        out.append("  exec " + _shell_single_quote(helper_path) + ' "$@"\n')
        out.append("fi\n")
    if (fallback or "").strip() != "":
        out.append("if [ -x " + _shell_single_quote(fallback) + " ]; then\n")
        out.append("  exec " + _shell_single_quote(fallback) + ' "$@"\n')
        out.append("fi\n")
    out.append('echo "agentflow: mcp helper is not available in this sandbox" >&2\n')
    out.append("exit 127\n")
    return "".join(out)


def _go_arch() -> str:
    import platform

    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    if machine in ("i386", "i686", "x86"):
        return "386"
    return machine


def docker_runner_helper_path() -> str:
    self_path = _os_executable()
    pattern = (os.environ.get("AGENTFLOW_RUNNER_BINARY") or "").strip()
    if "{os}" not in pattern:
        pattern = os.path.join(os.path.dirname(self_path), "agentflow-runner-{os}-{arch}")
    path = pattern.replace("{os}", "linux").replace("{arch}", _go_arch())
    try:
        os.stat(path)
        host = os.stat(self_path)
        helper = os.stat(path)
        if os.path.samestat(helper, host):
            raise ValueError(f"Docker Git/MCP helper path aliases the host Runner: {path}")
    except FileNotFoundError:
        pass
    return path


async def _install_mcp_call_helper_for_sandbox(
    ctx: Any, sandbox: Any, workspace: str, dest: str
) -> None:
    if _driver(sandbox) != "docker" or sys.platform.startswith("linux"):
        install_mcp_call_helper(workspace, dest)
        return
    src = docker_runner_helper_path()
    wait = _docker_runner_helper_wait(ctx)
    if wait is not None:
        result = wait(ctx, src)
        if asyncio.iscoroutine(result) or hasattr(result, "__await__"):
            await result
    try:
        os.stat(src)
    except OSError as exc:
        raise RuntimeError(
            "Docker Git/MCP helper requires a Linux runner binary: set AGENTFLOW_RUNNER_BINARY with {os} and {arch}: "
            + str(exc)
        ) from exc
    install_mcp_call_helper_from(workspace, src, dest)


def _docker_runner_helper_wait(ctx: Any) -> Any:
    if ctx is None:
        return None
    if isinstance(ctx, dict):
        return ctx.get("docker_runner_helper_wait")
    return getattr(ctx, "docker_runner_helper_wait", None)


def with_docker_runner_helper_wait(ctx: Any, wait: Any) -> Any:
    if isinstance(ctx, dict):
        out = dict(ctx)
        out["docker_runner_helper_wait"] = wait
        return out

    class _Ctx:
        def __init__(self, inner: Any) -> None:
            self._inner = inner
            self.docker_runner_helper_wait = wait

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    return _Ctx(ctx)


def install_mcp_call_helper(workspace: str, dest: str) -> None:
    install_mcp_call_helper_from(workspace, _os_executable(), dest)


def install_mcp_call_helper_from(workspace: str, src: str, dest: str) -> None:
    from .managed_files import open_workspace_path, write_managed_reader

    src_info = os.stat(src)
    base, rel = open_workspace_path(workspace, dest)
    dest_abs = os.path.join(base, rel)
    try:
        dst_info = os.lstat(dest_abs)
    except FileNotFoundError:
        dst_info = None
    if dst_info is not None:
        if not stat.S_ISREG(dst_info.st_mode):
            raise ValueError("MCP helper is not a regular file")
        if dst_info.st_size == src_info.st_size and not (src_info.st_mtime > dst_info.st_mtime):
            return
    with open(src, "rb") as handle:
        write_managed_reader(workspace, dest, handle, 0o755)


def mcp_call_aliases(server: MCPServerDefinition) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []

    def add(value: str) -> None:
        value = (value or "").strip()
        if value == "" or value.lower() in seen:
            return
        seen.add(value.lower())
        out.append(value)

    add(server.id)
    add(server.market_id)
    add(server.name)
    try:
        parsed = urllib.parse.urlsplit(server.url or "")
        raw_path = parsed.path.rstrip("/")
        if raw_path == "":
            base = "."
        else:
            base = posixpath.basename(raw_path)
            if base == "":
                base = "/"
        add(base)
    except ValueError:
        pass
    if (server.id or "").startswith("mcp-"):
        parts = server.id.split("-")
        if len(parts) >= 2:
            add(parts[1])
    return out


def mcp_call_config_servers(servers: list[MCPServerDefinition]) -> list[MCPCallServer]:
    out: list[MCPCallServer] = []
    for server in servers:
        transport = (server.transport or "").strip().lower()
        if transport == "":
            transport = "stdio"
        if transport == "http" and (server.url or "").strip() == "":
            continue
        if transport == "stdio" and (server.command or "").strip() == "":
            continue
        out.append(
            MCPCallServer(
                id=server.id,
                name=server.name,
                market_id=server.market_id,
                url=server.url,
                transport=transport,
                command=server.command,
                args=list(server.args or []),
                cwd=mcp_runtime_working_directory(server),
                environment=resolve_map(dict(server.environment or {})),
                auth_type=server.auth_type,
                credential_kind=server.credential_kind,
                headers=dict(server.headers or {}),
                timeout_sec=int(server.timeout_sec or 0),
                aliases=mcp_call_aliases(server),
            )
        )
    return out


async def prepare_mcp_call(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    servers: list[MCPServerDefinition],
) -> dict[str, str]:
    from .managed_files import write_managed_file

    host_root = mcp_call_host_dir(workspace)
    host_bin = os.path.join(host_root, "bin")
    try:
        _ensure_control_directory(workspace, "runtime", "bin")
    except Exception as exc:
        raise RuntimeError(f"create mcp call dir: {exc}") from exc
    driver = _driver(sandbox)
    runtime_servers = prepare_mcp_servers_for_driver(servers, driver)
    for index, server in enumerate(servers):
        if managed_mcp_process_runtime(server, driver):
            runtime_servers[index].command = os.path.join(
                workspace, runtime_servers[index].command.replace("/", os.sep)
            )
    cfg = MCPCallConfigFile(servers=mcp_call_config_servers(runtime_servers))
    raw = _go_json_indent(cfg.to_wire()).encode("utf-8")
    config_host = os.path.join(host_root, "mcp-servers.json")
    try:
        write_managed_file(workspace, config_host, raw, 0o600)
    except Exception as exc:
        raise RuntimeError(f"write mcp call config: {exc}") from exc
    helper_host = os.path.join(host_bin, "agentflow-helper")
    await _install_mcp_call_helper_for_sandbox(ctx, sandbox, workspace, helper_host)
    wrapper_host = os.path.join(host_bin, "agentflow")
    self_path = _os_executable()
    helper_exec = helper_host
    config_env = config_host
    wrapper_env = wrapper_host
    fallback = (self_path or "").strip()
    if _driver(sandbox) == "docker":
        helper_exec = mcp_call_guest_path("bin/agentflow-helper")
        config_env = mcp_call_guest_path("mcp-servers.json")
        wrapper_env = mcp_call_guest_path("bin/agentflow")
        fallback = ""
    try:
        write_managed_file(
            workspace, wrapper_host, mcp_call_wrapper_script(helper_exec, fallback).encode("utf-8"), 0o700
        )
    except Exception as exc:
        raise RuntimeError(f"write mcp call wrapper: {exc}") from exc
    return {
        MCP_CALL_CONFIG_ENV: config_env,
        MCP_CALL_BIN_ENV: wrapper_env,
    }


async def bind_mcp_call_environment(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    environment: dict[str, str],
    servers: list[MCPServerDefinition],
) -> None:
    prepared = await prepare_mcp_call(ctx, sandbox, workspace, servers)
    for key, value in prepared.items():
        if key == "PATH":
            continue
        environment[key] = value


def sandbox_isolates_process(sandbox: Any) -> bool:
    return _driver(sandbox) in ("docker", "bwrap", "seatbelt")


def _inject_shell_preamble(argv: list[str], preamble: str) -> tuple[list[str], bool]:
    if len(argv) < 3 or preamble.strip() == "":
        return argv, False
    if os.path.basename(argv[0]) not in ("sh", "bash", "zsh", "dash", "ksh", "ash"):
        return argv, False
    out = list(argv)
    for i in range(1, len(out) - 1):
        if out[i] in ("-c", "-lc", "-cl"):
            out[i + 1] = preamble + out[i + 1]
            return out, True
    return argv, False


def _wrap_isolated_mcp_call_exec(argv: list[str]) -> list[str]:
    if not argv:
        return argv
    return ["sh", "-c", ISOLATED_MCP_CALL_PREAMBLE + 'exec "$0" "$@"', *argv]


def bind_mcp_call_argv(sandbox: Any, argv: list[str]) -> list[str]:
    if _driver(sandbox) == "docker":
        return argv
    if sandbox_isolates_process(sandbox):
        out, ok = _inject_shell_preamble(argv, ISOLATED_MCP_CALL_PREAMBLE)
        if ok:
            return out
        return _wrap_isolated_mcp_call_exec(argv)
    out, ok = _inject_shell_preamble(argv, LOCAL_MCP_CALL_PREAMBLE)
    if ok:
        return out
    return argv


async def script_mcp_environment(
    ctx: Any, sandbox: Any, workspace: str, servers: list[MCPServerDefinition]
) -> dict[str, str]:
    env: dict[str, str] = {}
    await bind_mcp_call_environment(ctx, sandbox, workspace, env, servers)
    return env


def load_mcp_call_config() -> MCPCallConfigFile:
    config_path = (os.environ.get(MCP_CALL_CONFIG_ENV) or "").strip()
    if config_path == "":
        raise ValueError("未注入 MCP：agentflow mcp call 只在脚本、门禁或 Hook 里可用")
    try:
        with open(config_path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise ValueError(f"read mcp config: {exc}") from exc
    try:
        data = json.loads(raw.decode("utf-8"))
        return MCPCallConfigFile.from_wire(data)
    except Exception as exc:
        raise ValueError(f"decode mcp config: {exc}") from exc


def mcp_call_server_matches(server: MCPCallServer, lower: str) -> bool:
    if (
        server.id.lower() == lower
        or server.market_id.lower() == lower
        or server.name.lower() == lower
    ):
        return True
    for alias in server.aliases or []:
        if (alias or "").strip().lower() == lower:
            return True
    return False


def match_mcp_call_server(servers: list[MCPCallServer], query: str) -> MCPCallServer:
    query = (query or "").strip()
    if query == "":
        raise ValueError("请指定要调用的 MCP")
    lower = query.lower()
    matches = [server for server in servers if mcp_call_server_matches(server, lower)]
    if len(matches) == 1:
        return matches[0]
    if len(matches) > 1:
        names = "、".join(f"{server.name} ({server.id})" for server in matches)
        raise ValueError(f'MCP "{query}" 匹配到多个：{names}')
    raise ValueError(f'当前任务没有 MCP "{query}"')


def authorization_header(headers: dict[str, str] | None) -> str:
    for key, value in (headers or {}).items():
        if (key or "").strip().lower() == "authorization":
            return (value or "").strip()
    return ""


async def run_mcp_call_cli(args: list[str], stdout: TextIO | None = None, stderr: TextIO | None = None) -> bool:
    if not args or args[0] != "mcp":
        return False
    raise SystemExit(await mcp_call_main(args[1:], stdout=stdout, stderr=stderr))


async def mcp_call_main(
    args: list[str], stdout: TextIO | None = None, stderr: TextIO | None = None
) -> int:
    out = stdout or sys.stdout
    err = stderr or sys.stderr
    if not args:
        print(MCP_CALL_USAGE, file=err)
        return 2
    try:
        if args[0] == "call":
            await mcp_call_invoke(args[1:], out)
            return 0
        if args[0] == "tools":
            await mcp_call_tools(args[1:], out)
            return 0
        if args[0] == "list":
            await mcp_call_list(out)
            return 0
    except Exception as exc:
        print(str(exc), file=err)
        return 1
    print(MCP_CALL_USAGE, file=err)
    return 2


def _check_http_auth(server: MCPCallServer) -> None:
    if (
        server.transport.strip().lower() == "http"
        and server.auth_type.strip() != ""
        and authorization_header(server.headers) == ""
    ):
        if server.auth_type.strip().lower() == MCP_AUTH_CREDENTIAL:
            raise ValueError(f'MCP {server.name} 需要凭证 "{server.credential_kind}"：请先在个人凭证中配置')
        raise ValueError(f"MCP {server.name} 需要 GitHub Git Token：请先在个人凭证中配置")


def _parse_tool_args(raw_args: str) -> dict[str, Any]:
    try:
        parsed = json.loads(raw_args)
    except ValueError as exc:
        raise ValueError(f"工具参数必须是 JSON 对象: {exc}") from exc
    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        type_name = {
            list: "array",
            str: "string",
            bool: "bool",
            int: "number",
            float: "number",
        }.get(type(parsed), type(parsed).__name__)
        raise ValueError(
            "工具参数必须是 JSON 对象: json: cannot unmarshal "
            + type_name
            + " into Go value of type map[string]interface {}"
        )
    return parsed


async def mcp_call_invoke(args: list[str], stdout: TextIO | None = None) -> None:
    out = stdout or sys.stdout
    if len(args) < 2:
        raise ValueError(MCP_CALL_USAGE)
    cfg = load_mcp_call_config()
    server = match_mcp_call_server(cfg.servers, args[0])
    _check_http_auth(server)
    tool = (args[1] or "").strip()
    if tool == "":
        raise ValueError("请指定 MCP 工具名")
    raw_args = "{}"
    if len(args) >= 3:
        raw_args = (args[2] or "").strip()
    if raw_args == "":
        raw_args = "{}"
    parsed = _parse_tool_args(raw_args)
    if server.transport.strip().lower() == "http":
        from hhcortex.mcpclient import new_client

        client = new_client(server.url, server.headers)
        if server.timeout_sec > 0:
            client = client.with_timeout(float(server.timeout_sec))
        try:
            text = await client.call_tool(tool, parsed)
        finally:
            await client.close()
    else:
        text = await stdio_mcp_call(server, tool, parsed)
    print(text, file=out)


async def mcp_call_list(stdout: TextIO | None = None) -> None:
    out = stdout or sys.stdout
    cfg = load_mcp_call_config()
    rows: list[dict[str, Any]] = []
    for server in cfg.servers:
        row: dict[str, Any] = {"id": server.id, "name": server.name}
        if server.market_id != "":
            row["marketId"] = server.market_id
        row["transport"] = server.transport
        if server.url != "":
            row["url"] = server.url
        if server.command != "":
            row["command"] = server.command
        if server.aliases:
            row["aliases"] = list(server.aliases)
        rows.append(row)
    print(_go_json_indent(rows), file=out)


async def mcp_call_tools(args: list[str], stdout: TextIO | None = None) -> None:
    out = stdout or sys.stdout
    if len(args) < 1:
        raise ValueError(MCP_CALL_USAGE)
    cfg = load_mcp_call_config()
    server = match_mcp_call_server(cfg.servers, args[0])
    _check_http_auth(server)
    names: list[str] = []
    if server.transport.strip().lower() == "http":
        from hhcortex.mcpclient import new_client

        client = new_client(server.url, server.headers)
        if server.timeout_sec > 0:
            client = client.with_timeout(float(server.timeout_sec))
        try:
            tools = await client.list_tools()
        finally:
            await client.close()
        for tool in tools:
            name = getattr(tool, "name", "")
            if name.strip() != "":
                names.append(name)
    else:
        names = await stdio_mcp_tools(server)
    print(_go_json_indent(names), file=out)


async def stdio_mcp_call(server: MCPCallServer, tool: str, args: dict[str, Any]) -> str:
    raw = await run_stdio_mcp(server, "tools/call", {"name": tool, "arguments": args})
    text = raw.decode("utf-8", errors="replace")
    try:
        result = json.loads(text)
    except ValueError:
        return text.strip()
    if not isinstance(result, dict):
        return text.strip()
    content = result.get("content")
    if content is not None and not isinstance(content, list):
        return text.strip()
    blocks: list[str] = []
    for block in content or []:
        if not isinstance(block, dict):
            return text.strip()
        if block.get("type") == "text" and isinstance(block.get("text"), str) and block.get("text") != "":
            blocks.append(block["text"])
    is_error = bool(result.get("isError", False))
    if is_error:
        raise ValueError("mcp tool " + tool + ": " + "\n".join(blocks))
    return "\n".join(blocks)


async def stdio_mcp_tools(server: MCPCallServer) -> list[str]:
    raw = await run_stdio_mcp(server, "tools/list", {})
    text = raw.decode("utf-8", errors="replace")
    try:
        result = json.loads(text)
    except ValueError as exc:
        raise ValueError(str(exc)) from exc
    if not isinstance(result, dict):
        raise ValueError("cannot unmarshal into struct")
    tools = result.get("tools")
    if tools is None:
        tools = []
    if not isinstance(tools, list):
        raise ValueError("cannot unmarshal tools")
    out: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = tool.get("name")
        if isinstance(name, str) and name.strip() != "":
            out.append(name)
    return out


def _append_environment(base: dict[str, str], overlay: dict[str, str]) -> dict[str, str]:
    out = dict(base)
    for key in sorted((overlay or {}).keys()):
        out[key] = overlay[key]
    return out


def _config_root_dir() -> str:
    config_path = (os.environ.get(MCP_CALL_CONFIG_ENV) or "").strip()
    return os.path.dirname(os.path.dirname(os.path.dirname(config_path)))


async def run_stdio_mcp(server: MCPCallServer, method: str, params: Any) -> bytes:
    timeout = float(server.timeout_sec) if server.timeout_sec > 0 else 60.0
    cwd = None
    if server.cwd != "":
        cwd = os.path.join(_config_root_dir(), server.cwd.replace("/", os.sep))
    env = _append_environment(dict(os.environ), server.environment or {})
    argv = [server.command, *server.args]
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=env,
            limit=4 << 20,
        )
    except (OSError, ValueError) as exc:
        raise ValueError(f"start stdio MCP {server.name}: {exc}") from exc

    stderr_chunks: list[bytes] = []

    async def drain_stderr() -> None:
        assert proc.stderr is not None
        while True:
            chunk = await proc.stderr.read(65536)
            if not chunk:
                return
            stderr_chunks.append(chunk)

    stderr_task = asyncio.create_task(drain_stderr())

    async def write_rpc(value: Any) -> None:
        assert proc.stdin is not None
        raw = _go_json_dumps(value) + "\n"
        proc.stdin.write(raw.encode("utf-8"))
        await proc.stdin.drain()

    async def read_result(expected_id: int) -> bytes:
        assert proc.stdout is not None
        while True:
            line = await proc.stdout.readline()
            if not line:
                return b""
            try:
                resp = json.loads(line.decode("utf-8", errors="replace"))
            except ValueError:
                continue
            if not isinstance(resp, dict):
                continue
            if resp.get("id") != expected_id:
                continue
            error = resp.get("error")
            if isinstance(error, dict):
                code = error.get("code", 0)
                message = error.get("message", "")
                raise ValueError(f"mcp error [{code}]: {message}")
            if "result" in resp:
                return _go_json_dumps(resp["result"]).encode("utf-8")
            return b"null"

    async def stderr_text() -> str:
        await asyncio.sleep(0)
        if not stderr_task.done():
            try:
                await asyncio.wait_for(asyncio.shield(stderr_task), timeout=1.0)
            except (TimeoutError, asyncio.CancelledError):
                pass
        return b"".join(stderr_chunks).decode("utf-8", errors="replace")

    async def exchange() -> bytes:
        try:
            await write_rpc(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {
                        "protocolVersion": "2024-11-05",
                        "capabilities": {},
                        "clientInfo": {"name": "agentflow-script", "version": "1"},
                    },
                }
            )
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        init_error: ValueError | None = None
        try:
            init_result = await read_result(1)
            if init_result == b"":
                text = await stderr_text()
                init_error = ValueError(f"stdio MCP exited before response: {text.strip()}")
        except ValueError as exc:
            init_error = ValueError(f"mcp init: {exc}")
        if init_error is not None:
            if str(init_error).startswith("stdio MCP exited before response:"):
                raise ValueError(f"mcp init: {init_error}")
            raise init_error
        try:
            await write_rpc({"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
            await write_rpc({"jsonrpc": "2.0", "id": 2, "method": method, "params": params})
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise ValueError(str(exc)) from exc
        return await read_result(2)

    try:
        try:
            result = await asyncio.wait_for(exchange(), timeout=timeout)
        except TimeoutError as exc:
            raise TimeoutError("context deadline exceeded") from exc
        if result == b"":
            text = await stderr_text()
            raise ValueError(f"stdio MCP exited before response: {text.strip()}")
        return result
    finally:
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        try:
            await proc.wait()
        except Exception:
            pass
        if not stderr_task.done():
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass