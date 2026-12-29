"""Materialize and mock the HHCortex Gate MCP server."""

from __future__ import annotations

import json
import os
import platform
import subprocess
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any

from hhcortex.domain.models import GateFinding, GateResult, MCPServerDefinition

GATE_MCP_SERVER_ID = "agentflow-gate"
_GATE_MCP_BUILD_MU = threading.Lock()


def _go_os() -> str:
    name = platform.system().lower()
    if name == "windows":
        return "windows"
    if name == "darwin":
        return "darwin"
    return "linux"


def _go_arch() -> str:
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64"):
        return "amd64"
    if machine in ("aarch64", "arm64"):
        return "arm64"
    if machine in ("i386", "i686", "x86"):
        return "386"
    return machine


def _go_project_root_hint() -> str:
    return str(Path(__file__).resolve().parents[3])


def valid_executable_file(path: str) -> bool:
    try:
        info = os.stat(path)
    except OSError:
        return False
    return not os.path.isdir(path) and info.st_size > 0


def _dir_exists(path: str) -> bool:
    try:
        os.stat(path)
    except OSError:
        return False
    return os.path.isdir(path)


def _valid_source_root(root: str) -> bool:
    return valid_executable_file(os.path.join(root, "go.mod")) and _dir_exists(
        os.path.join(root, "cmd", "agentflow-gate-mcp")
    )


def gate_mcp_source_root() -> str:
    root = (os.environ.get("AGENTFLOW_SOURCE_ROOT") or "").strip()
    if root != "":
        return root if _valid_source_root(root) else ""
    start = os.getcwd()
    current = start
    while True:
        if _valid_source_root(current):
            return current
        parent = os.path.dirname(current)
        if parent == current:
            return ""
        current = parent


def expand_platform_path(pattern: str, target_os: str, target_arch: str) -> str:
    return pattern.replace("{os}", target_os).replace("{arch}", target_arch)


def _build_artifact_fresh(cache: str, root: str) -> bool:
    try:
        info = os.stat(cache)
    except OSError:
        return False
    if os.path.isdir(cache) or info.st_size == 0:
        return False
    binary_time = info.st_mtime
    fresh = True
    skip_names = {"vendor", "testdata", "web", "docs", "node_modules"}
    for dirpath, dirnames, filenames in os.walk(root):
        if not fresh:
            break
        dirnames[:] = [d for d in dirnames if not d.startswith(".")]
        dirnames[:] = [d for d in dirnames if d not in skip_names]
        for filename in filenames:
            full = os.path.join(dirpath, filename)
            if filename.endswith((".go", "go.mod", "go.sum")):
                try:
                    if os.stat(full).st_mtime > binary_time:
                        fresh = False
                        break
                except OSError:
                    pass
    return fresh


def _os_executable() -> str:
    if getattr(sys, "frozen", False):
        return sys.executable
    return os.path.abspath(sys.argv[0]) if sys.argv and sys.argv[0] else sys.executable


def resolve_gate_mcp_binary(target_os: str, target_arch: str) -> str:
    if target_os not in ("darwin", "linux"):
        raise ValueError(f"unsupported gate MCP operating system {json.dumps(target_os, ensure_ascii=False)}")
    if target_arch not in ("amd64", "arm64"):
        raise ValueError(f"unsupported gate MCP architecture {json.dumps(target_arch, ensure_ascii=False)}")
    pattern = (os.environ.get("AGENTFLOW_GATE_MCP_BINARY") or "").strip()
    if pattern != "":
        path = expand_platform_path(pattern, target_os, target_arch)
        if valid_executable_file(path):
            return path
        raise ValueError(f"gate MCP binary {target_os}/{target_arch} is not deployed at {path}")
    executable = _os_executable()
    if executable:
        directory = os.path.dirname(executable)
        for name in (f"agentflow-gate-mcp-{target_os}-{target_arch}", "agentflow-gate-mcp"):
            path = os.path.join(directory, name)
            if valid_executable_file(path) and (
                name != "agentflow-gate-mcp" or (target_os == _go_os() and target_arch == _go_arch())
            ):
                return path
    root = gate_mcp_source_root()
    if root == "" or not _valid_source_root(root):
        # The checkout may be absent; fail only if the source tree is truly unavailable.
        root = gate_mcp_source_root()
    if root == "":
        raise ValueError(
            f"gate MCP binary {target_os}/{target_arch} is unavailable; deploy AGENTFLOW_GATE_MCP_BINARY or AGENTFLOW_SOURCE_ROOT"
        )
    with _GATE_MCP_BUILD_MU:
        cache = os.path.join(tempfile.gettempdir(), f"agentflow-gate-mcp-{target_os}-{target_arch}")
        if not _build_artifact_fresh(cache, root):
            env = dict(os.environ)
            env["CGO_ENABLED"] = "0"
            env["GOOS"] = target_os
            env["GOARCH"] = target_arch
            try:
                proc = subprocess.run(
                    ["go", "build", "-o", cache, "./cmd/agentflow-gate-mcp"],
                    cwd=root,
                    env=env,
                    capture_output=True,
                    check=False,
                )
            except OSError as exc:
                raise RuntimeError(
                    f"build gate MCP binary {target_os}/{target_arch}: {exc}: "
                ) from exc
            if proc.returncode != 0:
                out = (proc.stdout + proc.stderr).decode("utf-8", errors="replace")
                raise RuntimeError(
                    f"build gate MCP binary {target_os}/{target_arch}: exit status {proc.returncode}: {out.strip()}"
                )
        return cache


def materialize_gate_mcp(
    workspace: str,
    config_root: str,
    binary_rel: str,
    result_path: str,
    driver: str,
) -> MCPServerDefinition:
    from .managed_files import clean_native, to_slash, write_managed_file

    result_path = to_slash(clean_native((result_path or "").strip()))
    if (
        result_path in (".", "..")
        or os.path.isabs(result_path)
        or result_path.startswith("../")
        or (len(result_path) >= 2 and result_path[1] == ":")
    ):
        raise ValueError(f'invalid gate result path "{result_path}"')
    target_os = "linux" if (driver or "").strip().lower() == "docker" else _go_os()
    source = resolve_gate_mcp_binary(target_os, _go_arch())
    try:
        with open(source, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise RuntimeError(f"read gate MCP binary: {exc}") from exc
    binary_path = os.path.join(config_root, "gate-mcp")
    write_managed_file(workspace, binary_path, raw, 0o700)
    return MCPServerDefinition(
        id=GATE_MCP_SERVER_ID,
        name="HHCortex Gate",
        transport="stdio",
        command=to_slash(binary_rel),
        environment={"AGENTFLOW_GATE_RESULT_PATH": result_path},
    )


def _mock_directives(instructions: str, name: str) -> list[str]:
    prefix = "[[mock:" + name + "="
    values: list[str] = []
    text = instructions or ""
    while True:
        start = text.find(prefix)
        if start < 0:
            return values
        start += len(prefix)
        end = text.find("]]", start)
        if end < 0:
            return values
        values.append(text[start:end].strip())
        text = text[end + 2 :]


def mock_directive(instructions: str, name: str) -> str:
    values = _mock_directives(instructions, name)
    return values[0] if values else ""


def mock_gate_decision(agent: Any, result_path: str) -> str:
    prefix = "[[mock:gate="
    instructions = getattr(agent, "prompt", "") or ""
    start = instructions.find(prefix)
    if start < 0:
        return "pass"
    start += len(prefix)
    end = instructions.find("]]", start)
    if end < 0:
        return "pass"
    sequence = instructions[start:end].split(",")
    attempt = 1
    name = os.path.basename(result_path.replace("/", os.sep))
    value = name
    value = value.removeprefix("attempt-")
    stem, _ = os.path.splitext(value)
    if stem != "":
        try:
            parsed = int(stem)
            if parsed > 0:
                attempt = parsed
        except ValueError:
            pass
    index = min(attempt - 1, len(sequence) - 1)
    if index < 0:
        return "pass"
    decision = sequence[index].strip().lower()
    if decision in ("pass", "rework", "fail", "human"):
        return decision
    return "pass"


def mock_gate_result(agent: Any, result_path: str) -> GateResult:
    prompt = getattr(agent, "prompt", "") or ""
    decision = mock_gate_decision(agent, result_path)
    result = GateResult(
        decision=decision,
        reason=mock_directive(prompt, "reason"),
        action_required=mock_directive(prompt, "action"),
        summary=mock_directive(prompt, "summary"),
    )
    value = mock_directive(prompt, "route")
    if value != "":
        result.route = [part for part in value.split(",")]
    if result.reason == "":
        result.reason = "mock executor called submit_gate_result with " + decision
    if decision == "human" and result.action_required == "":
        result.action_required = "请确认当前证据是否足以允许流程继续"
    if decision == "rework" and result.action_required == "":
        result.action_required = "请上游节点根据评审发现完成修复后重新提交"
    for value in _mock_directives(prompt, "finding"):
        parts = value.split("|", 2)
        title = parts[0].strip()
        severity = ""
        evidence = ""
        if len(parts) > 1:
            severity, title = title, parts[1].strip()
        if len(parts) > 2:
            evidence = parts[2].strip()
        if title != "":
            result.findings.append(GateFinding(title=title, severity=severity, evidence=evidence))
    return result


def write_mock_gate_result(workspace: str, result_path: str, agent: Any) -> None:
    target = os.path.join(workspace, result_path.replace("/", os.sep))
    os.makedirs(os.path.dirname(target) or ".", mode=0o700, exist_ok=True)
    result = mock_gate_result(agent, result_path)
    raw = json.dumps(result.to_wire(), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    try:
        os.chmod(os.path.dirname(target), 0o700)
    except OSError:
        pass
    with open(target, "wb") as handle:
        handle.write(raw)
    try:
        os.chmod(target, 0o600)
    except OSError:
        pass