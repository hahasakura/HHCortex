"""Materialize MCP uploads and provision MCP process sandboxes."""

from __future__ import annotations

import dataclasses
import hashlib
import os
import shutil
import stat
from typing import Any

from hhcortex.domain.assets import normalize_skill_file_mode, validate_relative_file_path
from hhcortex.domain.models import AgentAssetBundle, MCPServerDefinition

from .identifier import safe_id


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


def _sandbox_id(sandbox: Any) -> str:
    method = getattr(sandbox, "sandbox_id", None)
    if callable(method):
        return str(method())
    value = getattr(sandbox, "id", None)
    if callable(value):
        return str(value())
    if value is not None:
        return str(value)
    return ""


def _resolve_map(values: dict[str, str] | None) -> dict[str, str]:
    from .mcp_call import resolve_map

    return resolve_map(values)


def _shell_single_quote(value: str) -> str:
    return "'" + value.replace("'", "'\"'\"'") + "'"


def mcp_runtime_working_directory(server: MCPServerDefinition) -> str:
    file_refs = server.file_refs or []
    if file_refs:
        root = os.path.join(".agentflow", "mcp", safe_id(server.id))
        cwd = (server.working_directory or "").strip()
        if cwd != "":
            root = os.path.join(root, os.path.normpath(cwd))
        return root.replace("\\", "/")
    cwd = (server.working_directory or "").strip()
    if cwd != "":
        return os.path.normpath(cwd).replace("\\", "/")
    return ""


def managed_mcp_process_runtime(server: MCPServerDefinition, driver: str) -> bool:
    driver = (driver or "").strip().lower()
    transport = (server.transport or "").strip().lower()
    return (
        driver in ("seatbelt", "bwrap")
        and (transport == "" or transport == "stdio")
        and (bool(server.file_refs) or (server.install_script or "").strip() != "")
    )


def mcp_runtime_root_rel(server: MCPServerDefinition) -> str:
    return os.path.join(".agentflow", "mcp-runtime", safe_id(server.id)).replace("\\", "/")


def mcp_runtime_environment(prefix: str) -> dict[str, str]:
    return {
        "PREFIX": prefix,
        "HOME": os.path.join(prefix, "home"),
        "TMPDIR": os.path.join(prefix, "tmp"),
        "XDG_CACHE_HOME": os.path.join(prefix, "cache"),
        "XDG_CONFIG_HOME": os.path.join(prefix, "config"),
        "XDG_DATA_HOME": os.path.join(prefix, "data"),
        "NPM_CONFIG_PREFIX": prefix,
        "NPM_CONFIG_CACHE": os.path.join(prefix, "cache", "npm"),
        "COMPOSER_HOME": os.path.join(prefix, "composer"),
        "COMPOSER_CACHE_DIR": os.path.join(prefix, "cache", "composer"),
        "COMPOSER_BIN_DIR": os.path.join(prefix, "bin"),
        "PYTHONUSERBASE": prefix,
        "PIP_USER": "1",
        "PIP_CACHE_DIR": os.path.join(prefix, "cache", "pip"),
        "GOBIN": os.path.join(prefix, "bin"),
        "GOPATH": os.path.join(prefix, "go"),
        "CARGO_HOME": os.path.join(prefix, "cargo"),
        "GEM_HOME": os.path.join(prefix, "gems"),
        "BUNDLE_PATH": os.path.join(prefix, "bundle"),
        "AGENTFLOW_MCP_PREFIX": prefix,
    }


def mcp_runtime_path_dirs(workspace: str, prefix: str, server: MCPServerDefinition) -> list[str]:
    seen: dict[str, bool] = {}
    dirs: list[str] = []

    def add(path: str) -> None:
        path = os.path.normpath(path)
        if path in ("", ".") or seen.get(path):
            return
        seen[path] = True
        dirs.append(path)

    for entry in server.path_entries or []:
        if (entry or "").strip() == "" or os.path.isabs(entry):
            continue
        add(os.path.join(prefix, entry.replace("/", os.sep)))
    for entry in [
        "bin",
        "sbin",
        os.path.join(".local", "bin"),
        os.path.join("home", ".local", "bin"),
        ".",
        os.path.join("node_modules", ".bin"),
        os.path.join("cargo", "bin"),
        os.path.join("gems", "bin"),
        os.path.join("venv", "bin"),
    ]:
        if entry == ".":
            add(prefix)
        else:
            add(os.path.join(prefix, entry))
    cwd = mcp_runtime_working_directory(server)
    if cwd == "":
        cwd = "."
    add(os.path.join(workspace, cwd.replace("/", os.sep), "node_modules", ".bin"))
    return dirs


def mcp_runtime_path(workspace: str, prefix: str, server: MCPServerDefinition) -> str:
    return os.pathsep.join(mcp_runtime_path_dirs(workspace, prefix, server))


def _copy_server(server: MCPServerDefinition) -> MCPServerDefinition:
    return MCPServerDefinition(**{f: getattr(server, f) for f in MCPServerDefinition.__dataclass_fields__})


def prepare_mcp_servers_for_driver(servers: list[MCPServerDefinition], driver: str) -> list[MCPServerDefinition]:
    out = [_copy_server(server) for server in servers]
    for server in out:
        if not managed_mcp_process_runtime(server, driver):
            continue
        server.command = os.path.join(mcp_runtime_root_rel(server), "launch").replace("\\", "/")
        server.args = []
        server.working_directory = ""
        server.file_refs = []
    return out


def without_unprovisionable_mcp(
    sandbox: Any, assets: AgentAssetBundle
) -> tuple[AgentAssetBundle, list[str]]:
    if sandbox is not None and _driver(sandbox) != "local":
        return assets, []
    skipped: list[str] = []
    kept: list[MCPServerDefinition] = []
    for server in assets.mcp_servers:
        transport = (server.transport or "").strip().lower()
        stdio = transport == "stdio" or (server.transport or "").strip() == ""
        if stdio and (server.install_script or "").strip() != "":
            skipped.append(server.name)
            continue
        kept.append(server)
    assets.mcp_servers = kept
    return assets, skipped


def _ensure_control_directory(workspace: str, *elements: str) -> str:
    for element in elements:
        if element in ("", ".", "..") or os.path.basename(element) != element:
            raise ValueError(f'invalid AgentFlow control path segment "{element}"')
    base = os.path.abspath(workspace)
    current = os.path.join(base, ".agentflow")
    os.makedirs(current, mode=0o700, exist_ok=True)
    for element in elements:
        current = os.path.join(current, element)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            os.mkdir(current, 0o700)
            continue
        if stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"workspace path is a symlink: {element}")
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {current}")
    return current


async def provision_mcp_assets(
    ctx: Any,
    sandbox: Any,
    workspace: str,
    assets: AgentAssetBundle,
    sink: Any = None,
) -> None:
    for server in assets.mcp_servers:
        transport = (server.transport or "").strip().lower()
        if transport != "stdio" and (server.transport or "").strip() != "":
            continue
        server_id = safe_id(server.id)
        if server_id == "":
            raise ValueError(f'MCP server id "{server.id}" cannot be used as a runtime path')
        files = (assets.mcp_files or {}).get(server.id) or {}
        meta_files = {k: v or b"" for k, v in files.items()}
        hash_value = mcp_provision_hash(server, meta_files)
        materialize_mcp_files(workspace, server, server_id, meta_files, hash_value)
        if managed_mcp_process_runtime(server, _driver(sandbox)):
            prepare_mcp_process_runtime(workspace, server)
        script = (server.install_script or "").strip()
        if script == "":
            continue
        if sandbox is None or _driver(sandbox) == "local":
            raise ValueError(f"MCP {server.name} 安装脚本要求使用 docker、bwrap 或 seatbelt 隔离沙箱")
        cwd = mcp_runtime_working_directory(server)
        if cwd == "":
            cwd = "."
        marker = os.path.join(
            ".agentflow",
            "runtime",
            "mcp-provision",
            server_id + "-" + hash_value + "-" + safe_id(_sandbox_id(sandbox)) + ".done",
        ).replace("\\", "/")
        if _driver(sandbox) == "docker":
            marker = "/tmp/agentflow-mcp-provision/" + server_id + "-" + hash_value + ".done"
        command = "if [ -f " + _shell_single_quote(marker) + " ]; then exit 0; fi\n"
        environment = _resolve_map(server.environment)
        if managed_mcp_process_runtime(server, _driver(sandbox)):
            prefix = os.path.join(workspace, mcp_runtime_root_rel(server).replace("/", os.sep))
            environment.update(mcp_runtime_environment(prefix))
            command += (
                "PATH="
                + _shell_single_quote(mcp_runtime_path(workspace, prefix, server))
                + ':"$PATH"\nexport PATH\n'
            )
        command += (
            "cd "
            + _shell_single_quote(cwd)
            + "\nsh -c "
            + _shell_single_quote(script)
            + "\nmkdir -p "
            + _shell_single_quote(os.path.dirname(marker).replace("\\", "/"))
            + "\ntouch "
            + _shell_single_quote(marker)
        )
        spec = _with_environment({"argv": ["sh", "-lc", command], "provider": "mcp-provision"}, environment)
        try:
            await sandbox.exec(ctx, spec, sink)
        except Exception as exc:
            raise RuntimeError(f"provision MCP {server.name}: {exc}") from exc


def _with_environment(command: Any, environment: dict[str, str]) -> Any:
    if dataclasses.is_dataclass(command) and not isinstance(command, type):
        return dataclasses.replace(command, environment=environment)
    if isinstance(command, dict):
        out = dict(command)
        out["environment"] = environment
        return out
    from types import SimpleNamespace

    argv = getattr(command, "argv", [])
    provider = getattr(command, "provider", "")
    return SimpleNamespace(argv=argv, provider=provider, environment=environment)


def prepare_mcp_process_runtime(workspace: str, server: MCPServerDefinition) -> None:
    from .managed_files import write_managed_file

    root = _ensure_control_directory(workspace, "mcp-runtime", safe_id(server.id))
    for directory in ("bin", "home", "tmp", "cache", "config", "data"):
        _ensure_control_directory(workspace, "mcp-runtime", safe_id(server.id), directory)
    cwd = mcp_runtime_working_directory(server)
    if cwd == "":
        cwd = "."
    parts: list[str] = []
    parts.append("#!/bin/sh\nset -e\n")
    parts.append('PREFIX=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)\n')
    parts.append('WORKSPACE=$(CDPATH= cd -- "$PREFIX/../../.." && pwd)\n')
    parts.append('export PREFIX AGENTFLOW_MCP_PREFIX="$PREFIX"\n')
    parts.append('export HOME="$PREFIX/home" TMPDIR="$PREFIX/tmp"\n')
    parts.append(
        'export XDG_CACHE_HOME="$PREFIX/cache" XDG_CONFIG_HOME="$PREFIX/config" XDG_DATA_HOME="$PREFIX/data"\n'
    )
    parts.append('export NPM_CONFIG_PREFIX="$PREFIX" NPM_CONFIG_CACHE="$PREFIX/cache/npm"\n')
    parts.append(
        'export COMPOSER_HOME="$PREFIX/composer" COMPOSER_CACHE_DIR="$PREFIX/cache/composer" COMPOSER_BIN_DIR="$PREFIX/bin"\n'
    )
    parts.append('export PYTHONUSERBASE="$PREFIX" PIP_USER=1 PIP_CACHE_DIR="$PREFIX/cache/pip"\n')
    parts.append(
        'export GOBIN="$PREFIX/bin" GOPATH="$PREFIX/go" CARGO_HOME="$PREFIX/cargo" GEM_HOME="$PREFIX/gems" BUNDLE_PATH="$PREFIX/bundle"\n'
    )
    parts.append(
        "PATH=" + _shell_single_quote(mcp_runtime_path(workspace, root, server)) + ':"$PATH"\nexport PATH\n'
    )
    parts.append('cd "$WORKSPACE"/' + _shell_single_quote(cwd.replace("\\", "/")) + "\n")
    parts.append("exec " + _shell_single_quote(server.command))
    for arg in server.args or []:
        parts.append(" " + _shell_single_quote(arg))
    parts.append("\n")
    write_managed_file(workspace, os.path.join(root, "launch"), "".join(parts).encode("utf-8"), 0o700)


def materialize_mcp_files(
    workspace: str,
    server: MCPServerDefinition,
    server_id: str,
    files: dict[str, bytes],
    hash_value: str,
) -> None:
    from .managed_files import open_workspace_path, reject_workspace_symlinks, write_managed_file

    if not server.file_refs:
        return
    if server_id == "" or safe_id(server_id) != server_id:
        raise ValueError(f'invalid MCP runtime id "{server_id}"')
    for ref in server.file_refs:
        validate_relative_file_path(ref.path)
        if ref.path not in files:
            raise ValueError(f"MCP {server.id} missing uploaded file {ref.path}")
    target = os.path.join(workspace, ".agentflow", "mcp", server_id)
    base, root = open_workspace_path(workspace, target)
    state = os.path.join(".agentflow", "runtime", "mcp-sources", server_id + ".sha256")
    reject_workspace_symlinks(base, state)
    state_abs = os.path.join(base, state)
    try:
        with open(state_abs, "rb") as handle:
            raw = handle.read()
    except FileNotFoundError:
        raw = None
    except OSError:
        raise
    if raw is not None and raw.decode("utf-8", errors="replace").strip() == hash_value:
        return
    root_abs = os.path.join(base, root)
    if os.path.lexists(root_abs):
        if os.path.isdir(root_abs) and not os.path.islink(root_abs):
            shutil.rmtree(root_abs)
        else:
            os.unlink(root_abs)
    os.makedirs(root_abs, mode=0o700, exist_ok=True)
    for ref in server.file_refs:
        name = os.path.join(root_abs, ref.path.replace("/", os.sep))
        os.makedirs(os.path.dirname(name), mode=0o755, exist_ok=True)
        mode = normalize_skill_file_mode(int(ref.mode or 0))
        write_managed_file(workspace, name, files[ref.path], mode)
    state_dir = os.path.dirname(state_abs)
    os.makedirs(state_dir, mode=0o700, exist_ok=True)
    write_managed_file(workspace, state_abs, (hash_value + "\n").encode("utf-8"), 0o600)


def mcp_provision_hash(server: MCPServerDefinition, files: dict[str, bytes]) -> str:
    h = hashlib.sha256()
    h.update(b"mcp-process-runtime-v1")
    h.update((server.install_script or "").encode("utf-8"))
    h.update(b"\x00")
    h.update((server.working_directory or "").encode("utf-8"))
    for entry in server.path_entries or []:
        h.update(b"\x00")
        h.update(entry.encode("utf-8"))
    for name in sorted(files.keys()):
        h.update(b"\x00")
        h.update(name.encode("utf-8"))
        h.update(b"\x00")
        h.update(files[name] or b"")
    return h.hexdigest()[:16]