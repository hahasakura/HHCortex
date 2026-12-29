"""Bind CodeBuddy API credentials and enterprise endpoint settings."""

from __future__ import annotations

import hashlib
import json
import os
import stat
from typing import Any

from hhcortex.domain import user as domain_user

from .managed_files import from_slash, is_local_path, write_managed_file
from .provider import drop_arg_with_value


def _go_json_marshal(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    for char, escape in (
        ("<", "\\u003c"),
        (">", "\\u003e"),
        ("&", "\\u0026"),
        ("\u2028", "\\u2028"),
        ("\u2029", "\\u2029"),
    ):
        text = text.replace(char, escape)
    return text


def _ensure_control_directory(workspace: str, *elements: str) -> str:
    from .materialize import ensure_control_directory

    try:
        return ensure_control_directory(workspace, *elements)
    except ImportError:
        base = os.path.abspath(workspace)
        current = os.path.join(base, ".agentflow")
        os.makedirs(current, exist_ok=True)
        for element in elements:
            current = os.path.join(current, element)
            os.makedirs(current, exist_ok=True)
        return current


def bind_code_buddy_credential(
    argv: list[str],
    env: dict[str, str],
    credential: Any,
    workspace: str,
    config_root: str,
    docker: bool,
) -> list[str]:
    environment = str(getattr(credential, "internet_environment", "") or "").strip()
    base_url = str(getattr(credential, "base_url", "") or "").strip()
    env["CODEBUDDY_API_KEY"] = str(getattr(credential, "api_key", "") or "").strip()
    env["CODEBUDDY_INTERNET_ENVIRONMENT"] = environment
    env["CODEBUDDY_BASE_URL"] = base_url
    if not domain_user.codebuddy_uses_enterprise_endpoint(environment):
        return argv
    if base_url == "":
        raise domain_user.err_code_buddy_enterprise_endpoint_required
    if not domain_user.valid_cli_base_url(base_url):
        raise ValueError("CodeBuddy 企业服务地址必须是有效的 HTTP(S) 地址")
    env["CODEBUDDY_BASE_URL"] = ""
    env["CODEBUDDY_AUTH_TOKEN"] = ""
    environment = environment.lower()
    env["CODEBUDDY_INTERNET_ENVIRONMENT"] = environment
    return code_buddy_endpoint_argv(
        argv, base_url.rstrip("/"), environment, workspace, config_root, docker
    )


BindCodeBuddyCredential = bind_code_buddy_credential


def code_buddy_endpoint_argv(
    argv: list[str],
    endpoint: str,
    environment: str,
    workspace: str,
    config_root: str,
    docker: bool,
) -> list[str]:
    if len(argv) == 0:
        raise ValueError("CodeBuddy 命令为空")
    end = argv.index("--") if "--" in argv else len(argv)
    source = ""
    i = 1
    while i < end:
        if argv[i] == "--settings" and i + 1 < end:
            i += 1
            source = argv[i]
        elif argv[i].startswith("--settings="):
            source = argv[i][len("--settings="):]
        i += 1
    settings: dict[str, Any] = {}
    if source != "":
        if source.strip().startswith("{"):
            data = source.encode("utf-8")
        else:
            try:
                data = read_code_buddy_settings(source, workspace, config_root)
            except Exception as exc:
                raise ValueError(f"读取 CodeBuddy CLI 配置: {exc}") from exc
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (ValueError, UnicodeDecodeError) as exc:
            raise ValueError("CodeBuddy CLI 配置必须是 JSON 对象") from exc
        if not isinstance(parsed, dict):
            raise ValueError("CodeBuddy CLI 配置必须是 JSON 对象")
        settings = parsed
    settings_env: dict[str, Any] = {}
    raw_env = settings.get("env")
    if raw_env is not None:
        if not isinstance(raw_env, dict):
            raise ValueError("CodeBuddy CLI 配置的 env 必须是 JSON 对象")
        settings_env = dict(raw_env)
    settings_env["CODEBUDDY_INTERNET_ENVIRONMENT"] = environment
    settings["env"] = settings_env
    settings["endpoint"] = endpoint
    data = _go_json_marshal(settings).encode("utf-8")
    value = data.decode("utf-8")
    if source != "":
        dir_name = "codebuddy-settings"
        try:
            directory = _ensure_control_directory(workspace, dir_name)
        except Exception as exc:
            if isinstance(exc, (ValueError, RuntimeError)):
                raise
            raise ValueError(str(exc)) from exc
        name = hashlib.sha256(data).hexdigest() + ".json"
        value = os.path.join(directory, name)
        write_managed_file(workspace, value, data, 0o600)
        if docker:
            value = "/workspace/.agentflow/" + dir_name + "/" + name
    bound = drop_arg_with_value(argv[:end], "--settings")
    bound = [bound[0], "--settings", value, *bound[1:]] if bound else ["--settings", value]
    return [*bound, *argv[end:]]


CodeBuddyEndpointArgv = code_buddy_endpoint_argv


def read_code_buddy_settings(path: str, workspace: str, config_root: str) -> bytes:
    root_path = workspace
    relative = path
    if os.path.isabs(path):
        try:
            relative = os.path.relpath(path, workspace)
        except ValueError:
            relative = path
        if not is_local_path(relative) and config_root != "":
            root_path = config_root
            try:
                relative = os.path.relpath(path, config_root)
            except ValueError:
                relative = path
    relative = from_slash(relative)
    if not is_local_path(relative) or relative in ("", "."):
        raise ValueError("配置文件位于执行目录之外")
    root_abs = os.path.realpath(root_path)
    target_abs = os.path.join(root_abs, relative)
    try:
        resolved = os.path.realpath(target_abs)
        common = os.path.commonpath([root_abs, resolved])
    except ValueError as exc:
        raise ValueError("配置文件位于执行目录之外") from exc
    if common != root_abs:
        raise ValueError("配置文件位于执行目录之外")
    info = os.stat(resolved)
    if not stat.S_ISREG(info.st_mode) or info.st_size > (1 << 20):
        raise ValueError("无效的 CodeBuddy CLI 配置文件")
    with open(resolved, "rb") as handle:
        data = handle.read((1 << 20) + 1)
    if len(data) > (1 << 20):
        raise ValueError("无效的 CodeBuddy CLI 配置文件")
    return data


ReadCodeBuddySettings = read_code_buddy_settings
__all__ = [
    "bind_code_buddy_credential",
    "code_buddy_endpoint_argv",
    "read_code_buddy_settings",
]