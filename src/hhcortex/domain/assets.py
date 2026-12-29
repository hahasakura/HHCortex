"""Catalog asset validation: sandbox profiles, MCP servers and file refs."""

from __future__ import annotations

import copy
import json

from hhcortex.gofmt import go_quote

from .constants import (
    DockerSandboxMaxCPUMillicores,
    DockerSandboxMaxMemoryMiB,
    DockerSandboxMaxStorageMiB,
    DockerSandboxMinCPUMillicores,
    DockerSandboxMinMemoryMiB,
    MCPFileMaxBytes,
    SandboxDriverBwrap,
    SandboxDriverDocker,
    SandboxDriverLocal,
    SandboxDriverNative,
    SandboxDriverSeatbelt,
    SkillFileMaxBytes,
)
from .models import (
    DockerfileDefinition,
    MCPServerDefinition,
    RunnerSandboxSpec,
    SandboxProfile,
    SkillFileRef,
)
from .user import DomainError

SkillMaxFileCount = 500
SkillTotalMaxBytes = 64 << 20
MCPMaxFileCount = SkillMaxFileCount
MCPTotalMaxBytes = SkillTotalMaxBytes


def _quote(value: str) -> str:
    return go_quote(value)


def sandbox_has_cpu_memory_limits(profile: SandboxProfile) -> bool:
    return profile.cpu_millicores != 0 or profile.memory_mib != 0


def sandbox_supports_isolated_command_gate(profile: SandboxProfile) -> bool:
    return profile.driver.strip().lower() == SandboxDriverDocker and not profile.privileged


def sandbox_supports_dependency_cache(profile: SandboxProfile) -> bool:
    return (
        profile.driver.strip() == SandboxDriverDocker
        and not profile.privileged
        and not profile.read_only_root_fs
        and not profile.network_disabled
    )


def validate_sandbox_resource_limits(profile: SandboxProfile) -> None:
    if not sandbox_has_cpu_memory_limits(profile) and profile.storage_mib == 0:
        return
    if profile.driver.strip() != SandboxDriverDocker:
        raise DomainError("只有 Docker 沙箱可以配置 CPU、内存和存储上限")
    if profile.cpu_millicores != 0 and (
        profile.cpu_millicores < DockerSandboxMinCPUMillicores
        or profile.cpu_millicores > DockerSandboxMaxCPUMillicores
    ):
        raise DomainError(
            f"cpuMillicores 必须为 0 或 {DockerSandboxMinCPUMillicores} 至 {DockerSandboxMaxCPUMillicores} 之间的整数"
        )
    if profile.memory_mib != 0 and (
        profile.memory_mib < DockerSandboxMinMemoryMiB or profile.memory_mib > DockerSandboxMaxMemoryMiB
    ):
        raise DomainError(
            f"memoryMiB 必须为 0 或 {DockerSandboxMinMemoryMiB} 至 {DockerSandboxMaxMemoryMiB} 之间的整数"
        )
    if profile.storage_mib < 0 or profile.storage_mib > DockerSandboxMaxStorageMiB:
        raise DomainError(f"storageMiB 必须为 0 至 {DockerSandboxMaxStorageMiB} 之间的整数")


def validate_resource_limits(profile: SandboxProfile) -> None:
    """Compatibility alias for ``SandboxProfile.ValidateResourceLimits``."""
    validate_sandbox_resource_limits(profile)


def validate_environment_variables(values: dict[str, str] | None) -> None:
    for key, value in (values or {}).items():
        if key == "" or any(ch in key for ch in "=\x00"):
            raise DomainError(f"invalid environment variable name {_quote(key)}")
        if "\x00" in value:
            raise DomainError(f"environment variable {_quote(key)} contains NUL")


def validate_relative_file_path(name: str) -> None:
    clean = (name or "").strip().replace("\\", "/")
    if clean == "" or clean == ".":
        raise DomainError(f"invalid file path {_quote(name)}")
    if clean.startswith("/") or "/" in clean[:1] or ":" in clean:
        raise DomainError(f"invalid file path {_quote(name)}")
    for part in clean.split("/"):
        if part == "" or part == "." or part == "..":
            raise DomainError(f"invalid file path {_quote(name)}")


def validate_managed_files(files: dict[str, str] | None) -> None:
    for name in files or {}:
        validate_relative_file_path(name)


def validate_sandbox_assets(profile: SandboxProfile) -> None:
    driver = profile.driver.strip()
    if driver not in (SandboxDriverDocker, SandboxDriverNative, SandboxDriverSeatbelt, SandboxDriverBwrap):
        if driver == SandboxDriverLocal:
            raise DomainError("local 沙箱已移除，请改用 native 沙箱")
        raise DomainError(f"不支持的沙箱类型 {_quote(profile.driver)}")
    validate_sandbox_resource_limits(profile)
    is_docker = driver == SandboxDriverDocker
    if profile.dependency_cache and not sandbox_supports_dependency_cache(profile):
        raise DomainError("依赖下载缓存需要联网、非特权且根文件系统可写的 Docker 沙箱")
    if is_docker and (profile.dockerfile is None or profile.dockerfile.content.strip() == ""):
        raise DomainError("Docker 沙箱需要 Dockerfile 内容")
    if not is_docker and profile.dockerfile is not None:
        raise DomainError("只有 Docker 沙箱可以配置 Dockerfile")
    if profile.dockerfile is not None:
        try:
            validate_managed_files(profile.dockerfile.files)
        except DomainError as exc:
            raise DomainError("构建上下文：" + str(exc)) from exc
    validate_environment_variables(profile.environment)


def runner_sandbox(profile: SandboxProfile) -> RunnerSandboxSpec:
    out = copy.deepcopy(profile)
    out.description = ""
    out.dockerfile = None
    spec = RunnerSandboxSpec(profile=out)
    dockerfile = profile.dockerfile
    if dockerfile is not None and dockerfile.content.strip() != "":
        out.dockerfile_id = profile.id
        spec.dockerfile = DockerfileDefinition(
            id=profile.id,
            name=profile.name,
            project_id=profile.project_id,
            shared=profile.shared,
            content=dockerfile.content,
            files=dict(dockerfile.files or {}),
        )
    return spec


def conversation_sandbox_driver(driver: str) -> bool:
    return (driver or "").strip() in (
        SandboxDriverDocker,
        SandboxDriverNative,
        SandboxDriverSeatbelt,
        SandboxDriverBwrap,
    )


def validate_frozen_sandbox(profile: SandboxProfile) -> None:
    if (profile.driver or "").strip() == SandboxDriverLocal:
        raise DomainError(f"沙箱 {profile.id} 使用已移除的 local 类型，请改用 native 沙箱后重新发起")
    validate_sandbox_resource_limits(profile)


def resolve_sandbox_driver(driver: str, goos: str) -> str:
    value = (driver or "").strip()
    if value != SandboxDriverNative:
        return value
    system = (goos or "").strip().lower()
    if system == "darwin":
        return SandboxDriverSeatbelt
    if system == "linux":
        return SandboxDriverBwrap
    if system == "":
        return value
    raise DomainError(f"系统轻量隔离（native）仅支持 macOS 与 Linux，当前执行机器为 {goos}")


def normalize_skill_file_mode(mode: int) -> int:
    if mode & 0o777 == 0:
        return 0o644
    return mode & 0o777


def validate_skill_file_refs(refs: list[SkillFileRef]) -> None:
    for ref in refs:
        validate_relative_file_path(ref.path)
        if ref.size < 0 or ref.size > SkillFileMaxBytes:
            raise DomainError(f"skill file {ref.path} exceeds the {SkillFileMaxBytes >> 20}MB limit")


def validate_mcp_server(server: MCPServerDefinition) -> None:
    if server.id.strip() == "" or server.name.strip() == "":
        raise DomainError("MCP 需要 id 和 name")
    _validate_mcp_transport(server)
    if server.timeout_sec < 0 or server.timeout_sec > 600:
        raise DomainError("timeoutSec 需在 0–600 之间")
    _validate_mcp_scope(server)
    _validate_mcp_auth(server)


def _validate_mcp_transport(server: MCPServerDefinition) -> None:
    transport = server.transport.strip()
    if transport == "http":
        if not server.url.startswith("http://") and not server.url.startswith("https://"):
            raise DomainError("HTTP MCP 需要有效的 url")
        return
    if transport in ("stdio", ""):
        _validate_mcp_stdio(server)
        return
    raise DomainError("transport 只能是 stdio 或 http")


def _validate_mcp_stdio(server: MCPServerDefinition) -> None:
    if server.command.strip() == "":
        raise DomainError("stdio MCP 需要 command")
    if "\x00" in server.install_script:
        raise DomainError("MCP 安装脚本不能包含 NUL")
    cwd = server.working_directory.strip()
    if cwd != "":
        try:
            validate_relative_file_path(cwd)
        except DomainError as exc:
            raise DomainError("workingDirectory: " + str(exc)) from exc
    for entry in server.path_entries:
        try:
            validate_relative_file_path(entry)
        except DomainError as exc:
            raise DomainError("pathEntries: " + str(exc)) from exc
    for ref in server.file_refs:
        validate_relative_file_path(ref.path)
        if ref.size < 0 or ref.size > MCPFileMaxBytes:
            raise DomainError(f"MCP file {ref.path} exceeds the 1MB limit")


def _validate_mcp_scope(server: MCPServerDefinition) -> None:
    scope = server.scope.strip()
    if scope == "":
        return
    if scope == "project":
        if server.project_id.strip() == "":
            raise DomainError("项目级 MCP 需要 projectId")
        if server.owner_user_id != 0:
            raise DomainError("项目级 MCP 不能设置 ownerUserId")
        return
    if scope == "personal":
        if server.owner_user_id <= 0:
            raise DomainError("个人级 MCP 需要 ownerUserId")
        if server.project_id.strip() != "":
            raise DomainError("个人级 MCP 不能设置 projectId")
        if server.market_id.strip() != "":
            raise DomainError("市场 MCP 只能安装到项目，个人级 MCP 必须为自定义")
        return
    raise DomainError("scope 只能为空、project 或 personal")


def _has_authorization_header(headers: dict[str, str] | None) -> bool:
    for key in headers or {}:
        if key.strip().lower() == "authorization":
            return True
    return False


def _validate_mcp_auth(server: MCPServerDefinition) -> None:
    auth_type = server.auth_type.strip()
    if auth_type not in ("", "github-token", "credential"):
        raise DomainError("authType must be empty, github-token or credential")
    if server.auth_type == "github-token" and server.transport.strip() != "http":
        raise DomainError("GitHub 令牌认证仅支持 HTTP MCP")
    if server.auth_type == "credential":
        if server.transport.strip() != "http":
            raise DomainError("credential authentication requires an HTTP MCP")
        if server.credential_kind.strip() == "":
            raise DomainError("credential authentication requires credentialKind")
    if server.auth_type == "github-token" and _has_authorization_header(server.headers):
        raise DomainError("GitHub 令牌认证不允许在资产 Headers 中保存 Authorization")
    if server.auth_type == "credential" and _has_authorization_header(server.headers):
        raise DomainError("credential authentication must not store an Authorization header on the asset")


def _decode_mcp(raw: object, cls: type):
    if not isinstance(raw, dict):
        return None
    try:
        return cls.from_wire(raw)
    except (ValueError, TypeError):
        return None


def parse_mcp_import(raw: str | bytes) -> list[MCPServerDefinition]:
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    trimmed = (raw or "").strip()
    if trimmed == "":
        raise DomainError("空的 MCP JSON")
    try:
        data = json.loads(trimmed)
    except ValueError as exc:
        raise DomainError("JSON 不是 MCP 对象、数组或 mcpServers 映射") from exc
    if isinstance(data, list):
        if len(data) == 0:
            raise DomainError("空的 MCP 列表")
        out: list[MCPServerDefinition] = []
        for item in data:
            if not isinstance(item, dict):
                raise DomainError("JSON 不是 MCP 对象、数组或 mcpServers 映射")
            server = _decode_mcp(item, MCPServerDefinition)
            if server is None:
                raise DomainError("JSON 不是 MCP 对象、数组或 mcpServers 映射")
            out.append(server)
        return out
    if isinstance(data, dict):
        one = _decode_mcp(data, MCPServerDefinition)
        if one is not None and one.id.strip() != "" and one.name.strip() != "":
            return [one]
        for key in ("mcpServers", "servers"):
            nested = data.get(key)
            if isinstance(nested, (dict, list)) and nested:
                return parse_mcp_import(json.dumps(nested))
        if data:
            out = []
            for ident, value in data.items():
                if not isinstance(value, dict):
                    continue
                server = _decode_mcp(value, MCPServerDefinition)
                if server is None:
                    continue
                if server.id.strip() == "":
                    server.id = ident
                out.append(server)
            if out:
                return out
    raise DomainError("JSON 不是 MCP 对象、数组或 mcpServers 映射")