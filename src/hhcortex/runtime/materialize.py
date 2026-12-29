"""Materialize an Agent invocation into a workspace.

Writes the AgentFlow control tree under
``.agentflow`` (shared rule/mcp catalogs, per-agent bindings, config and
invocation state) and returns the compiled invocation configuration.
"""

from __future__ import annotations

import datetime as dt
import json
import os
import posixpath
import re
import shutil
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hhcortex import locale
from hhcortex.domain.models import (
    AgentAssetBundle,
    AgentDefinition,
    ExecutorDefinition,
    MCPServerDefinition,
    RuleDefinition,
)
from hhcortex.domain.user import DomainError
from hhcortex.domain.workflow import localized_template_role

from .identifier import safe_id
from .managed_files import (
    clean_native,
    from_slash,
    go_quote,
    maybe_await,
    to_slash,
    write_managed_file,
)
from .workspace_locks import lock_workspace, refresh_shared_control_directory

_RESERVED_AGENT_IDS = {
    "skills",
    "rules",
    "mcp",
    "hooks",
    "config",
    "bindings",
    "runtime",
    "inputs",
    "isolation",
    "environment",
    "docker",
}

_CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS = (
    "CodeBuddy can run an Agent in the background with run_in_background=true. Continue independent work after "
    "dispatch and wait when you need the result.\n"
    "If the Agent call assigns a team, ask the member to send its result to the leader and wait for the matching "
    "inbox message. TaskOutput reports teammate status.\n"
    "For a standalone background Agent, use TaskOutput with block=true to collect the result."
)

_AGENT_CLI_MCP_PATHS = {
    "opencode": ".config/opencode/opencode.json",
    "cursor": ".cursor/mcp.json",
    "agy": ".gemini/config/mcp_config.json",
    "kimi": ".kimi-code/mcp.json",
    "pi": ".pi/agent/mcp.json",
    "dsh": ".dsh/agentflow-mcp.json",
}

_AGENT_CLI_LABELS = {
    "opencode": "OpenCode",
    "cursor": "Cursor CLI",
    "agy": "Antigravity",
    "kimi": "Kimi Code",
    "pi": "Pi",
    "dsh": "DeepSeek Harness",
    "zcode": "ZCode",
}

_SECRET_PLACEHOLDER = re.compile(r"\$\{secret:([^}]+)\}")


@dataclass
class CompiledConfig:
    args: list[str] = field(default_factory=list)
    agent_root: str = ""
    runtime_root: str = ""
    hook_file: str = ""
    hook_output: str = ""
    hooks: list[Any] = field(default_factory=list)
    has_skills: bool = False
    has_mcp: bool = False
    agent_id: str = ""
    system_prompt: str = ""
    codex_mcp_header_env: dict[str, str] = field(default_factory=dict)


compiledConfig = CompiledConfig


def _now_utc_rfc3339() -> str:
    now = dt.datetime.now(dt.UTC)
    if now.microsecond:
        return now.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    return now.strftime("%Y-%m-%dT%H:%M:%SZ")


def _attr(obj: Any, *names: str, default: Any = None) -> Any:
    if obj is None:
        return default
    for name in names:
        if hasattr(obj, name):
            value = getattr(obj, name)
            if value is not None:
                return value
    if isinstance(obj, dict):
        for name in names:
            if name in obj:
                return obj[name]
    return default


def reserved_agent_id(agent_id: str) -> bool:
    return agent_id in _RESERVED_AGENT_IDS


def ensure_directory_no_symlink(path: str, mode: int) -> None:
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        os.mkdir(path, mode)
        return
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise RuntimeError(f"runtime path is not a real directory: {path}")


def _ensure_agentflow_root(workspace: str) -> None:
    try:
        info = os.lstat(workspace)
    except FileNotFoundError as exc:
        raise FileNotFoundError(workspace) from exc
    if not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("runtime path is not a real directory: .agentflow")
    root = os.path.join(workspace, ".agentflow")
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        info = None
    if info is None:
        try:
            os.mkdir(root, 0o700)
            return
        except FileExistsError:
            info = os.lstat(root)
    if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
        raise RuntimeError("runtime path is not a real directory: .agentflow")


def ensure_control_root(workspace: str) -> None:
    _ensure_agentflow_root(workspace)
    try:
        from .git_isolation import ensure_agent_flow_git_excludes
    except ImportError:
        return
    result = ensure_agent_flow_git_excludes(workspace)
    if hasattr(result, "__await__"):
        import asyncio

        asyncio.get_event_loop().run_until_complete(result)


def _ensure_control_subdir(base: str, rel_parts: list[str]) -> str:
    current = base
    for part in rel_parts:
        current = os.path.join(current, part)
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
                continue
            except FileExistsError:
                info = os.lstat(current)
        if not stat.S_ISDIR(info.st_mode) or stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"runtime path is not a real directory: {to_slash(rel_parts[: rel_parts.index(part) + 1])}")
    return current


def ensure_control_directory(workspace: str, *elements: str) -> str:
    for element in elements:
        if (
            element in ("", ".", "..")
            or os.path.basename(element) != element
            or "/" in element
            or "\\" in element
        ):
            raise RuntimeError(f"invalid AgentFlow control path segment {go_quote(element)}")
    ensure_control_root(workspace)
    base = os.path.join(workspace, ".agentflow")
    _ensure_control_subdir(base, list(elements))
    return os.path.join(base, *elements) if elements else base


def reset_control_directory(workspace: str, *elements: str) -> str:
    if not elements:
        raise RuntimeError("missing AgentFlow control directory")
    parent = ensure_control_directory(workspace, *elements[:-1])
    name = elements[-1]
    if name in ("", ".", "..") or os.path.basename(name) != name or "/" in name or "\\" in name:
        raise RuntimeError(f"invalid AgentFlow control path segment {go_quote(name)}")
    target = os.path.join(parent, name)
    # Validate confinement and reject symlink components.
    from .managed_files import open_workspace_path

    base, rel = open_workspace_path(workspace, target)
    _ = base
    abs_target = os.path.join(os.path.abspath(workspace), rel)
    try:
        info = os.lstat(abs_target)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISDIR(info.st_mode):
            raise RuntimeError(f"managed path is not a real directory: {target}")
        shutil.rmtree(abs_target)
    os.mkdir(abs_target, 0o700)
    return target


def replace_relative_symlink(path: str, target: str) -> None:
    if os.path.isabs(target):
        raise RuntimeError(f"AgentFlow link target must be relative: {target}")
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        info = None
    if info is not None:
        if not stat.S_ISLNK(info.st_mode):
            raise RuntimeError(f"Agent binding path is not a symlink: {path}")
        os.unlink(path)
    if os.name == "nt":
        target = target.replace("/", os.sep)
    os.symlink(target, path)


def prepare_runtime_root(workspace: str, invocation_id: str) -> str:
    return reset_control_directory(workspace, "runtime", invocation_id)


def materialize_agent_rules(workspace: str, binding_root: str, rules: list[RuleDefinition]) -> list[str]:
    rules.sort(key=lambda item: item.priority, reverse=True)
    lines: list[str] = []
    for rule in rules:
        rule_id = safe_id(rule.id)
        if rule_id == "":
            raise RuntimeError("rule id is required")
        rule_file = os.path.join(workspace, ".agentflow", "rules", rule_id + ".md")
        write_managed_file(workspace, rule_file, rule.content.encode("utf-8"), 0o600)
        replace_relative_symlink(
            os.path.join(binding_root, "rules", rule_id + ".md"),
            os.path.join("..", "..", "..", "rules", rule_id + ".md"),
        )
        lines.extend(["", "### " + rule.name, rule.content])
    return lines


def materialize_mcp_definitions(
    workspace: str, binding_root: str, servers: list[MCPServerDefinition]
) -> None:
    for server in servers:
        server_id = safe_id(server.id)
        if server_id == "":
            raise RuntimeError("MCP server id is required")
        definition = json.dumps(
            server.to_wire(), ensure_ascii=False, indent=2
        ).encode("utf-8")
        write_managed_file(
            workspace, os.path.join(workspace, ".agentflow", "mcp", server_id + ".json"), definition, 0o600
        )
        replace_relative_symlink(
            os.path.join(binding_root, "mcp", server_id + ".json"),
            os.path.join("..", "..", "..", "mcp", server_id + ".json"),
        )


def merge_mcp_servers(
    assets: list[MCPServerDefinition], local: list[MCPServerDefinition] | None
) -> list[MCPServerDefinition]:
    merged = list(assets)
    seen: set[str] = set()
    for server in merged:
        if server.id != "":
            seen.add(server.id)
    for server in local or []:
        if server.id == "" or server.id in seen:
            continue
        seen.add(server.id)
        merged.append(server)
    for server in assets:
        for alias in mcp_aliases(server):
            if alias in seen:
                continue
            seen.add(alias)
            clone = _clone_mcp_server(server)
            clone.id = alias
            merged.append(clone)
    return merged


def _clone_mcp_server(server: MCPServerDefinition) -> MCPServerDefinition:
    import copy

    return copy.copy(server)


def mcp_aliases(server: MCPServerDefinition) -> list[str]:
    if server.transport != "http":
        return []
    key = (server.id + " " + server.url).lower()
    out: list[str] = []
    if server.id == "gongfeng-delivery" or "gongfeng" in key:
        out.append("gongfeng")
    return out


def mcp_config_entries(servers: list[MCPServerDefinition]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for server in servers:
        if server.id == "":
            continue
        entry: dict[str, Any] = {}
        if server.transport == "http":
            entry["type"] = "http"
            entry["url"] = server.url
            headers = http_mcp_headers(server)
            if headers:
                entry["headers"] = headers
        else:
            entry["command"] = server.command
            if server.args:
                entry["args"] = list(server.args)
            cwd = mcp_runtime_working_directory(server)
            if cwd != "":
                entry["cwd"] = cwd
            env = resolve_map(server.environment)
            if env:
                entry["env"] = env
        out[server.id] = entry
    return out


def resolve_mcp_headers(server: MCPServerDefinition) -> dict[str, str]:
    return http_mcp_headers(server)


def http_mcp_headers(server: MCPServerDefinition) -> dict[str, str]:
    headers = server.headers or {}
    for key, value in headers.items():
        if "${secret:" in (value or ""):
            _resolved, ok = resolve_secret_string(value or "")
            if not ok:
                raise RuntimeError(
                    f"MCP {server.id} header {key}: ${{secret:}} is empty "
                    "(put the Bearer token in this MCP's Headers JSON)"
                )
    out = resolve_map(headers)
    if not _header_lookup(out, "X-Username")[1]:
        user = os.environ.get("AGENTFLOW_MCP_USERNAME", "").strip()
        if user:
            out["X-Username"] = user
    return {key: out[key] for key in sorted(out)}


def _header_lookup(headers: dict[str, str], name: str) -> tuple[str, bool]:
    target = name.lower()
    for key, value in headers.items():
        if key.lower() == target:
            return value, True
    return "", False


def mcp_usage_hint(kind: str, servers: list[MCPServerDefinition], lang: str) -> str:
    ids: list[str] = []
    has_gongfeng = False
    for server in servers:
        if server.id.strip() != "":
            ids.append(server.id)
        if server.transport != "http":
            continue
        key = (server.id + " " + server.url).lower()
        if server.id in ("gongfeng", "gongfeng-delivery") or "gongfeng" in key:
            has_gongfeng = True
    if not ids:
        return ""
    if lang == locale.ENGLISH:
        hint = (
            "## MCP tools\n\nEnabled tools for this node: "
            + ", ".join(ids)
            + ". Alias: gongfeng-delivery=gongfeng.\n"
        )
        hint += (
            "Find and call them in your CLI's native tool list. Availability depends on that list, not launch "
            "flags or environment variables. Do not call an HTTP MCP gateway with curl or expose its credentials.\n"
        )
        if has_gongfeng:
            hint += (
                "\n### Gongfeng MR checks\n"
                "Read mr-body.md for the project, IID, and head SHA. Use get_commit_combined_status for the actual "
                "HEAD and poll up to 20 times, 90 seconds apart, until required checks finish. For failed checks read "
                "search_merge_request_notes; get_review_intelligent_result supplies review feedback only. Use "
                "create_merge_request for a new MR, update_merge_request for the existing MR for this work, and "
                "create_merge_request_note for comments. Record automated review authentication errors without "
                "findings as SKIP_INFRA."
            )
        return hint
    parts: list[str] = []
    parts.append("## MCP 怎么用\n\n")
    parts.append("本节点的平台 MCP 配置已按 Agent allowlist 严格注入：")
    parts.append("、".join(ids))
    parts.append("。别名：gongfeng-delivery=gongfeng。\n")
    parts.append(mcp_delivery_hint(kind))
    parts.append(
        "工具是否可用以当前工具列表为准，不要根据进程命令行有没有 `--mcp-config` 或环境变量推断"
        "（AGENTFLOW_MCP_CONFIG 只给 `agentflow mcp call` 用）。直接调原生工具。HTTP MCP 禁止用 curl 打网关，"
        "禁止 Bash mcporter：JSON body 容易丢，参数会被静默截断。\n"
    )
    if has_gongfeng:
        parts.append("\n### 工蜂：看 MR / Checkers\n")
        parts.append("真值是 commit status，不是审查报告是否 SUCCESS。\n")
        parts.append("1. 读 mr-body.md，记下 project（group/repo）、iid、head SHA。\n")
        parts.append(
            "2. 原生 `get_commit_combined_status`（sha=当前 HEAD）。这是 Checkers 列表。"
            "轮询最多 20 轮、间隔 90s，直到应等项终态。\n"
        )
        parts.append(
            "3. 失败项再 `search_merge_request_notes` 翻页对齐建议；`get_review_intelligent_result` 只表示审查意见，"
            "**不等于** MR审查 pipeline 绿。\n"
        )
        parts.append("4. 创建 MR 用 `create_merge_request`；更新已有本轮 MR 才 `update_merge_request`；讨论区回评用 `create_merge_request_note`。\n")
        parts.append(
            "自动代码审查类检查失败若是 401 / no permission 等鉴权错误且没有代码审查结论，记 SKIP_INFRA，不要当成业务缺陷打回。\n"
        )
    return "".join(parts)


def mcp_delivery_hint(kind: str) -> str:
    if kind in ("claude-code", "codebuddy"):
        return (
            "这些 MCP 已写入 `--mcp-config .agentflow/config/<agent>/mcp.json`，会以原生工具出现"
            "（名称常为 mcp__<server>__*）。"
        )
    if kind == "codex":
        return "这些 MCP 已通过 Codex 启动参数 `-c mcp_servers.<server>.*` 注入，会以原生工具出现。"
    if kind == "cursor":
        rel = _agent_cli_mcp_path(kind)
        return (
            "这些 MCP 已写入 Cursor CLI 自己读取的 `$HOME/" + rel + "`（HOME 是平台为本 Agent 准备的私有目录）；"
            "Cursor CLI 没有 `--mcp-config` 参数，命令行里看不到属于正常情况。"
            "Cursor 按「服务 + 工具」调用 MCP，工具列表里名称形如 <server>-<tool>"
            "（例如 agentflow-gate-submit_gate_result）；没直接看到时先列出该服务的工具再调用。"
        )
    if _is_agent_cli(kind):
        rel = _agent_cli_mcp_path(kind)
        if rel:
            return (
                "这些 MCP 已写入 "
                + _agent_cli_label(kind)
                + " 自己读取的 `$HOME/"
                + rel
                + "`（HOME 是平台为本 Agent 准备的私有目录），该 CLI 不使用 `--mcp-config` 参数，会以原生工具出现。"
            )
    return "这些 MCP 已按当前执行器的原生方式注入，会以原生工具出现。"


def _is_agent_cli(kind: str) -> bool:
    try:
        from .agent_cli import is_agent_cli

        return bool(is_agent_cli(kind))
    except ImportError:
        return kind in _AGENT_CLI_MCP_PATHS or kind == "zcode"


def _agent_cli_mcp_path(kind: str) -> str:
    try:
        from .agent_cli import agent_cli_mcp_paths

        paths = agent_cli_mcp_paths
        if callable(paths):
            paths = paths()
        return str(paths.get(kind, ""))
    except ImportError:
        return _AGENT_CLI_MCP_PATHS.get(kind, "")


def _agent_cli_label(kind: str) -> str:
    try:
        from .agent_cli import agent_cli_label

        return str(agent_cli_label(kind))
    except ImportError:
        return _AGENT_CLI_LABELS.get(kind, kind)


def resolve_map(values: dict[str, str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for key, value in (values or {}).items():
        resolved, ok = resolve_secret_string(value or "")
        if not ok:
            continue
        out[key] = resolved
    return out


def resolve_secret_string(value: str) -> tuple[str, bool]:
    if "${secret:" not in value:
        return value, True
    missing = False

    def replace(match: re.Match[str]) -> str:
        nonlocal missing
        name = match.group(1)
        actual = os.environ.get(name, "").strip()
        if actual == "":
            missing = True
            return ""
        return actual

    resolved = _SECRET_PLACEHOLDER.sub(replace, value)
    if missing or "${secret:" in resolved:
        return "", False
    return resolved, True


def mcp_runtime_working_directory(server: MCPServerDefinition) -> str:
    try:
        from .mcp_provision import mcp_runtime_working_directory as impl

        return impl(server)
    except ImportError:
        return (server.working_directory or "").strip()


def _fallback_compile_selected_skill(agent_rel: str, skill: Any, files: dict[str, bytes | None] | None) -> Any:
    skill_id = safe_id(skill.id)
    if skill_id == "":
        raise RuntimeError("skill id is required")
    raw = (skill.content or "").encode("utf-8")
    files = files or {}
    if "SKILL.md" in files:
        upload = files.get("SKILL.md")
        raw = upload if isinstance(upload, bytes) else (upload.encode("utf-8") if upload else b"")
    body = _ensure_skill_frontmatter(raw, skill_id, skill.description or "")
    name, desc = _parse_skill_frontmatter(body)
    if name != skill_id:
        name = skill_id
    if desc == "":
        desc = (skill.description or "").strip()
    root = posixpath.join(to_slash(agent_rel), "skills", skill_id) if agent_rel else posixpath.join("skills", skill_id)
    if agent_rel == "":
        root = posixpath.join("skills", skill_id)
    return _FallbackSelectedSkill(skill=skill, id=skill_id, name=name, desc=desc, root=root, path=root + "/SKILL.md", body=body)


class _FallbackSelectedSkill:
    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def _yaml_scalar(value: str) -> str:
    value = " ".join(value.split()).strip()
    if value == "":
        return '""'
    if re.fullmatch(r"[A-Za-z0-9._/-]+", value):
        return value
    return json.dumps(value, ensure_ascii=False)


def _split_frontmatter(raw: bytes) -> tuple[str, str, bool]:
    text = raw.decode("utf-8", "replace").strip()
    if not text.startswith("---"):
        return "", "", False
    rest = text[3:].lstrip("\r\n")
    end = rest.find("\n---")
    if end < 0:
        return "", "", False
    return rest[:end], rest[end + 1:], True


def _parse_skill_frontmatter(body: bytes) -> tuple[str, str]:
    header, _, ok = _split_frontmatter(body)
    if not ok:
        return "", ""
    name = ""
    description = ""
    for line in header.split("\n"):
        if ":" not in line:
            continue
        key, value = line.rstrip("\r").split(":", 1)
        key = key.strip()
        value = _unquote_frontmatter(value.strip())
        if key == "name":
            name = value
        elif key == "description":
            description = value
    return name, description


def _unquote_frontmatter(value: str) -> str:
    if value == "":
        return ""
    if value.startswith('"'):
        try:
            return str(json.loads(value))
        except ValueError:
            pass
    if len(value) >= 2 and value.startswith("'") and value.endswith("'"):
        return value[1:-1]
    return value


def _ensure_skill_frontmatter(raw: bytes, skill_id: str, description: str) -> bytes:
    parts = _split_frontmatter(raw)
    ok = parts[2]
    if not ok:
        body = raw.decode("utf-8", "replace").strip()
        out = "---\nname: " + _yaml_scalar(skill_id) + "\ndescription: " + _yaml_scalar(description) + "\n---\n"
        if body:
            out += "\n" + body
            if not body.endswith("\n"):
                out += "\n"
        return out.encode("utf-8")
    text = raw
    name, desc = _parse_skill_frontmatter(text)
    if name != skill_id:
        text = _set_skill_frontmatter_field(text, "name", skill_id)
    if desc.strip() == "" and description.strip() != "":
        text = _set_skill_frontmatter_field(text, "description", description)
    return text


def _set_skill_frontmatter_field(raw: bytes, key: str, value: str) -> bytes:
    header, closing, ok = _split_frontmatter(raw)
    if not ok:
        return raw
    line = key + ": " + _yaml_scalar(value)
    lines = header.split("\n")
    found = False
    for index, existing in enumerate(lines):
        if ":" in existing.rstrip("\r"):
            existing_key = existing.rstrip("\r").split(":", 1)[0]
            if existing_key.strip() == key:
                lines[index] = line
                found = True
                break
    if not found:
        if header.strip() == "":
            lines = [line]
        else:
            lines = [line, *lines]
    header = "\n".join(lines)
    out = "---\n" + header
    if not header.endswith("\n"):
        out += "\n"
    out += closing
    if not closing.endswith("\n"):
        out += "\n"
    return out.encode("utf-8")


def _fallback_write_skill_files(directory: str, item: Any, binary: dict[str, bytes | None] | None) -> None:
    from hhcortex.domain.assets import normalize_skill_file_mode

    os.makedirs(directory, mode=0o755, exist_ok=True)
    with open(os.path.join(directory, "SKILL.md"), "wb") as handle:
        handle.write(item.body)

    def write_file(name: str, data: bytes, mode: int) -> None:
        if to_slash(name) == "SKILL.md":
            return
        clean = clean_native(name)
        if clean == "." or clean.startswith("..") or os.path.isabs(clean):
            raise RuntimeError(f"invalid skill file path {go_quote(name)}")
        target = os.path.join(directory, clean)
        os.makedirs(os.path.dirname(target), mode=0o755, exist_ok=True)
        with open(target, "wb") as handle:
            handle.write(data)
        try:
            os.chmod(target, mode)
        except OSError:
            pass

    for name, content in (item.skill.files or {}).items():
        write_file(name, content.encode("utf-8") if isinstance(content, str) else bytes(content), 0o644)
    files = binary or {}
    for ref in getattr(item.skill, "file_refs", None) or []:
        if ref.path not in files:
            continue
        data = files.get(ref.path)
        if data is None:
            data = b""
        if isinstance(data, str):
            data = data.encode("utf-8")
        write_file(ref.path, data, normalize_skill_file_mode(ref.mode))


async def _compile_selected_skill(agent_rel: str, skill: Any, files: dict[str, bytes | None] | None) -> Any:
    try:
        from .skill_md import compile_selected_skill
    except ImportError:
        return _fallback_compile_selected_skill(agent_rel, skill, files)
    return await maybe_await(compile_selected_skill(agent_rel, skill, files))


async def _write_skill_files(directory: str, item: Any, binary: dict[str, bytes | None] | None) -> None:
    try:
        from .skill_md import write_skill_files
    except ImportError:
        _fallback_write_skill_files(directory, item, binary)
        return
    await maybe_await(write_skill_files(directory, item, binary))


async def _materialize_agent_hooks(
    workspace: str, config_root: str, agent_rel: str, kind: str, hooks: list[Any]
) -> list[Any]:
    try:
        from .hooks import materialize_agent_hooks
    except ImportError:
        return []
    return await maybe_await(materialize_agent_hooks(workspace, config_root, agent_rel, kind, hooks))


async def _merge_agent_hook_definitions(system_hooks: list[Any], role_hooks: list[Any]) -> list[Any]:
    try:
        from .hooks import merge_agent_hook_definitions
    except ImportError:
        return list(system_hooks) + list(role_hooks)
    return await maybe_await(merge_agent_hook_definitions(system_hooks, role_hooks))


class _FallbackProvider:
    def system_hooks(self) -> list[Any]:
        return []

    async def materialize(self, context: Any) -> None:
        return None


async def _provider_for_kind(kind: str) -> Any:
    try:
        from .provider import provider_for_kind

        return await maybe_await(provider_for_kind(kind))
    except ImportError:
        return _FallbackProvider()


def _codebuddy_background_instructions() -> str:
    try:
        from .codebuddy_background_stream import CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS

        return str(CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS)
    except ImportError:
        return _CODE_BUDDY_BACKGROUND_AGENT_INSTRUCTIONS


async def _browser_usage_hint(servers: list[MCPServerDefinition], lang: str) -> str:
    try:
        from .browser import browser_usage_hint
    except ImportError:
        return ""
    return str(await maybe_await(browser_usage_hint(servers, lang)) or "")


async def _materialize_gate_mcp(
    workspace: str, config_root: str, binary_rel: str, result_path: str, driver: str
) -> MCPServerDefinition:
    from .gate_mcp import materialize_gate_mcp

    return await maybe_await(materialize_gate_mcp(workspace, config_root, binary_rel, result_path, driver))


def _prepare_mcp_servers_for_driver(
    servers: list[MCPServerDefinition], driver: str
) -> list[MCPServerDefinition]:
    try:
        from .mcp_provision import prepare_mcp_servers_for_driver
    except ImportError:
        return servers
    result = prepare_mcp_servers_for_driver(servers, driver)
    if hasattr(result, "__await__"):
        import asyncio

        return asyncio.get_event_loop().run_until_complete(result)
    return result


async def materialize(
    workspace: str,
    invocation_id: str,
    ex: ExecutorDefinition,
    a: AgentDefinition,
    assets: AgentAssetBundle,
) -> CompiledConfig:
    return await materialize_invocation(workspace, invocation_id, ex, a, assets, None)


async def materialize_invocation(
    workspace: str,
    invocation_id: str,
    ex: ExecutorDefinition,
    a: AgentDefinition,
    assets: AgentAssetBundle,
    options: Any,
) -> CompiledConfig:
    return await materialize_invocation_for_driver(workspace, invocation_id, ex, a, assets, options, "local")


async def materialize_invocation_for_driver(
    workspace: str,
    invocation_id: str,
    ex: ExecutorDefinition,
    a: AgentDefinition,
    assets: AgentAssetBundle,
    options: Any,
    driver: str,
) -> CompiledConfig:
    invocation_id = safe_id(invocation_id)
    if invocation_id == "":
        raise RuntimeError("empty invocation id")
    unlock = lock_workspace(workspace)
    try:
        return await _materialize_locked(workspace, invocation_id, ex, a, assets, options, driver)
    finally:
        unlock()


async def _materialize_locked(
    workspace: str,
    invocation_id: str,
    ex: ExecutorDefinition,
    a: AgentDefinition,
    assets: AgentAssetBundle,
    options: Any,
    driver: str,
) -> CompiledConfig:
    agent_id = safe_id(a.id)
    if agent_id == "":
        raise RuntimeError("agent id is required for runtime isolation")
    if reserved_agent_id(agent_id):
        raise RuntimeError(f"agent id {go_quote(agent_id)} conflicts with an AgentFlow control directory")
    provider = await _provider_for_kind(ex.kind)
    system_hooks_fn = getattr(provider, "system_hooks", None) or getattr(provider, "SystemHooks", None)
    system_hooks = await maybe_await(system_hooks_fn()) if callable(system_hooks_fn) else []
    effective_hooks = await _merge_agent_hook_definitions(system_hooks or [], a.hooks or [])
    agent_rel = posixpath.join(".agentflow", agent_id)
    runtime_rel = posixpath.join(".agentflow", "runtime", invocation_id)
    compiled = CompiledConfig(
        agent_root=agent_rel,
        runtime_root=runtime_rel,
        has_skills=len(assets.skills) > 0,
        agent_id=agent_id,
    )
    import copy

    slim = copy.copy(assets)
    slim.skill_files = {}
    slim.mcp_files = {}
    pkg = {
        "agent": a.to_wire(),
        "assets": slim.to_wire(),
        "compiledAt": _now_utc_rfc3339(),
        "executor": ex.to_wire(),
    }
    raw = json.dumps(pkg, ensure_ascii=False, indent=2).encode("utf-8")
    root = prepare_runtime_root(workspace, invocation_id)
    with open(os.path.join(root, "run-context.json"), "wb") as handle:
        handle.write(raw)
    try:
        os.chmod(os.path.join(root, "run-context.json"), 0o600)
    except OSError:
        pass
    if effective_hooks or ex.kind == "codebuddy":
        observation_root = os.path.join(root, "observability")
        os.makedirs(observation_root, mode=0o700, exist_ok=True)
        compiled.hook_file = os.path.join(observation_root, "hooks.ndjson")
        compiled.hook_output = posixpath.join(runtime_rel, "observability", "hooks.ndjson")
    for directory in ("skills", "rules", "mcp", "hooks", "config", "bindings"):
        ensure_control_directory(workspace, directory)
    binding_root = reset_control_directory(workspace, "bindings", agent_id)
    config_root = reset_control_directory(workspace, "config", agent_id)
    compiled.hooks = await _materialize_agent_hooks(
        workspace, config_root, agent_rel, ex.kind, effective_hooks
    )
    agent_root = reset_control_directory(workspace, agent_id)
    for kind in ("skills", "rules", "mcp"):
        os.mkdir(os.path.join(binding_root, kind), 0o700)
        replace_relative_symlink(
            os.path.join(agent_root, kind),
            posixpath.join("..", "bindings", agent_id, kind),
        )
    lang = _attr(options, "language", "Language", default="") or locale.CHINESE
    if lang == locale.ENGLISH and bool(_attr(options, "localize_builtin_assets", "LocalizeBuiltinAssets", default=False)):
        a = localized_template_role(a, lang)
        assets = copy.copy(assets)
        assets.rules = [copy.copy(rule) for rule in assets.rules]
        for rule in assets.rules:
            rule.name = locale.translate(lang, rule.name)
            rule.content = locale.translate(lang, rule.content)
    rule_lines = materialize_agent_rules(workspace, binding_root, assets.rules or [])
    lines: list[str] = ["# " + a.name, "", "## Rules", *rule_lines]
    if ex.kind == "codebuddy":
        lines.extend(
            [
                "",
                "## Background Agent results",
                _codebuddy_background_instructions(),
                "Collect results required by this step before submitting the gate decision.",
            ]
        )
    selected_skills: list[Any] = []
    for skill in assets.skills or []:
        item = await _compile_selected_skill(
            agent_rel, skill, (assets.skill_files or {}).get(skill.id)
        )
        selected_skills.append(item)
    lines.extend(
        [
            "",
            "## Selected Skills",
            "Only the skills linked to this Agent are available. Ignore repository or user-level Agent CLI configuration.",
            "",
            "If this CLI exposes a native Skill tool or slash command, invoke the skill by `name` below before doing the work. "
            + "Otherwise read SKILL.md, then follow it using the skill root for relative `scripts/`, `assets/`, and `references/` paths.",
        ]
    )
    for item in selected_skills:
        lines.extend(
            [
                "",
                "- name: `" + item.name + "` (id: " + item.id + ")",
                "  description: " + item.desc,
                "  skill.md: `" + item.path + "`",
                "  root: `" + item.root + "`",
            ]
        )
    content = ("\n".join(lines) + "\n").encode("utf-8")
    agent_system_path = os.path.join(config_root, "agent-system.md")
    with open(agent_system_path, "wb") as handle:
        handle.write(content)
    try:
        os.chmod(agent_system_path, 0o600)
    except OSError:
        pass
    replace_relative_symlink(
        os.path.join(agent_root, "agent-system.md"),
        posixpath.join("..", "config", agent_id, "agent-system.md"),
    )
    skill_paths: list[str] = []
    for item in selected_skills:
        skill_files_for_item = (assets.skill_files or {}).get(item.skill.id)

        # refreshSharedControlDirectory expects a synchronous builder; the
        # fallback helper is synchronous, while sibling async implementations
        # are awaited through the sync bridge.
        try:
            from .skill_md import write_skill_files as sibling_write

            def sync_build(directory: str, item: Any = item, files: Any = skill_files_for_item) -> None:
                result = sibling_write(directory, item, files)
                if hasattr(result, "__await__"):
                    import asyncio

                    asyncio.get_event_loop().run_until_complete(result)
        except ImportError:
            def sync_build(directory: str, item: Any = item, files: Any = skill_files_for_item) -> None:
                _fallback_write_skill_files(directory, item, files)

        refresh_shared_control_directory(workspace, sync_build, "skills", item.id)
        skill_paths.append(item.root)
        replace_relative_symlink(
            os.path.join(binding_root, "skills", item.id),
            posixpath.join("..", "..", "..", "skills", item.id),
        )
    merged_mcp = merge_mcp_servers(assets.mcp_servers or [], None)
    gate_result_path = str(_attr(options, "gate_result_path", "GateResultPath", default="") or "")
    if gate_result_path.strip() != "":
        gate_server = await _materialize_gate_mcp(
            workspace,
            config_root,
            posixpath.join(".agentflow", "config", agent_id, "gate-mcp"),
            gate_result_path,
            driver,
        )
        merged_mcp.append(gate_server)
    browser_mcp = _attr(options, "browser_mcp", "BrowserMCP", default=None)
    if browser_mcp is not None:
        merged_mcp.append(browser_mcp)
    compiled.has_mcp = len(merged_mcp) > 0
    hint = mcp_usage_hint(ex.kind, merged_mcp, lang)
    if hint != "":
        content = content + ("\n" + hint + await _browser_usage_hint(merged_mcp, lang)).encode("utf-8")
        with open(agent_system_path, "wb") as handle:
            handle.write(content)
    materialize_mcp_definitions(workspace, binding_root, merged_mcp)
    runtime_mcp = _prepare_mcp_servers_for_driver(merged_mcp, driver)
    entries = mcp_config_entries(runtime_mcp)
    mcp_raw = json.dumps(
        {"mcpServers": {key: entries[key] for key in sorted(entries)}},
        ensure_ascii=False,
        indent=2,
    ).encode("utf-8")
    mcp_path = os.path.join(config_root, "mcp.json")
    with open(mcp_path, "wb") as handle:
        handle.write(mcp_raw)
    try:
        os.chmod(mcp_path, 0o600)
    except OSError:
        pass
    replace_relative_symlink(
        os.path.join(agent_root, "mcp.json"),
        posixpath.join("..", "config", agent_id, "mcp.json"),
    )
    materialize_ctx: Any
    try:
        from .provider import providerMaterializeContext as ctx_cls
    except ImportError:
        ctx_cls = None

    def make_ctx() -> Any:
        if ctx_cls is not None:
            try:
                return ctx_cls(
                    workspace=workspace,
                    agent_id=agent_id,
                    agent_rel=agent_rel,
                    runtime_rel=runtime_rel,
                    config_root=config_root,
                    agent_root=agent_root,
                    content=content,
                    skill_paths=skill_paths,
                    mcp_servers=runtime_mcp,
                    gate_mcp=gate_result_path.strip() != "",
                    assets=assets,
                    compiled=compiled,
                )
            except TypeError:
                pass
        return _FallbackMaterializeContext(
            workspace=workspace,
            agent_id=agent_id,
            agent_rel=agent_rel,
            runtime_rel=runtime_rel,
            config_root=config_root,
            agent_root=agent_root,
            content=content,
            skill_paths=skill_paths,
            mcp_servers=runtime_mcp,
            gate_mcp=gate_result_path.strip() != "",
            assets=assets,
            compiled=compiled,
        )

    materialize_ctx = make_ctx()
    provider_fn = getattr(provider, "materialize", None) or getattr(provider, "Materialize", None)
    if callable(provider_fn):
        await maybe_await(provider_fn(materialize_ctx))
    return compiled


class _FallbackMaterializeContext:
    def __init__(self, **kwargs: Any) -> None:
        for key, value in kwargs.items():
            setattr(self, key, value)


def code_buddy_background_agent_instructions() -> str:
    return _codebuddy_background_instructions()


_ = (DomainError, from_slash, Callable)

__all__ = [
    "CompiledConfig",
    "code_buddy_background_agent_instructions",
    "compiledConfig",
    "ensure_control_directory",
    "ensure_control_root",
    "ensure_directory_no_symlink",
    "http_mcp_headers",
    "materialize",
    "materialize_agent_rules",
    "materialize_invocation",
    "materialize_invocation_for_driver",
    "materialize_mcp_definitions",
    "mcp_aliases",
    "mcp_config_entries",
    "mcp_delivery_hint",
    "mcp_runtime_working_directory",
    "mcp_usage_hint",
    "merge_mcp_servers",
    "prepare_runtime_root",
    "replace_relative_symlink",
    "reserved_agent_id",
    "reset_control_directory",
    "resolve_map",
    "resolve_mcp_headers",
    "resolve_secret_string",
]