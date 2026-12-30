"""Single-shot ``docker exec`` translated into scripted ``kubectl exec``."""

from __future__ import annotations

import os
import re
import secrets
import shlex
import subprocess
import sys
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .client import OwnershipError, get_pod, verify_owned_pod
from .names import browser_base_name, is_browser_name, pod_name
from .pod import WORKSPACE_TARGET
from .settings import KubeSettings

_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_ALLOWED_USERS = frozenset({"", "0", "root", "0:0", "root:root"})
EXEC_RUNTIME_DIR = ".agentflow/runtime/kubernetes-exec"
POD_EXEC_RUNTIME_DIR = "/workspace/" + EXEC_RUNTIME_DIR


class ExecRequestError(ValueError):
    """Invalid docker exec arguments."""


@dataclass
class ExecRequest:
    container: str = ""
    command: list[str] = field(default_factory=list)
    interactive: bool = False
    tty: bool = False
    workdir: str = ""
    user: str = ""
    env: dict[str, str] = field(default_factory=dict)


def _parse_exec_options(request: ExecRequest, argv: list[str], environ: Mapping[str, str]) -> list[str]:
    index = 0
    items = list(argv or [])
    while index < len(items):
        token = items[index]
        if token == "--":
            return items[index + 1:]
        if not token.startswith("-") or token == "-":
            return items[index:]
        option, sep, inline = token.partition("=")
        if option in ("-it", "-ti"):
            request.interactive = True
            request.tty = True
            index += 1
            continue
        if option in ("-i", "--interactive"):
            request.interactive = True
            index += 1
            continue
        if option in ("-t", "--tty"):
            request.tty = True
            index += 1
            continue
        if option in ("-e", "--env", "-w", "--workdir", "-u", "--user"):
            if sep:
                value = inline
            else:
                index += 1
                if index >= len(items):
                    raise ExecRequestError(f"docker exec option {option} requires a value")
                value = items[index]
            if option in ("-e", "--env"):
                name, eq, env_value = value.partition("=")
                if not _ENV_NAME_RE.fullmatch(name):
                    raise ExecRequestError(f"invalid environment variable name: {name!r}")
                request.env[name] = env_value if eq else str(environ.get(name, ""))
            elif option in ("-w", "--workdir"):
                if not value.startswith("/"):
                    raise ExecRequestError(f"workdir must be absolute: {value!r}")
                request.workdir = value
            else:
                request.user = value.strip()
            index += 1
            continue
        raise ExecRequestError(f"unsupported docker exec option: {token}")
    return []


def parse_docker_exec_argv(
    argv: list[str], *, environ: Mapping[str, str] | None = None
) -> ExecRequest:
    """Parse argv *after* the ``exec`` subcommand."""
    env = os.environ if environ is None else environ
    request = ExecRequest()
    rest = _parse_exec_options(request, argv, env)
    if not rest:
        raise ExecRequestError("docker exec requires a container name")
    request.container = rest[0].strip().lstrip("/")
    request.command = list(rest[1:])
    if request.container == "":
        raise ExecRequestError("docker exec requires a container name")
    if not request.command:
        raise ExecRequestError("docker exec requires a command")
    if request.user not in _ALLOWED_USERS:
        raise ExecRequestError(f"Kubernetes 工作区容器固定以 root 运行，不支持 --user {request.user!r}")
    return request


def build_exec_script(request: ExecRequest) -> str:
    """Render the self-deleting shell script executed inside the container."""
    lines = ["#!/bin/sh", 'rm -f "$0"']
    for name in sorted(request.env):
        if not _ENV_NAME_RE.fullmatch(name):
            raise ExecRequestError(f"invalid environment variable name: {name!r}")
        lines.append(f"export {name}={shlex.quote(request.env[name])}")
    lines.append("cd " + shlex.quote(request.workdir or WORKSPACE_TARGET))
    lines.append("exec " + " ".join(shlex.quote(part) for part in request.command))
    return "\n".join(lines) + "\n"


def write_exec_script(workspace_dir: str, content: str) -> tuple[str, str]:
    """Write the script into the shared workspace; returns (platform path, pod path)."""
    workspace_real = os.path.realpath(workspace_dir)
    script_dir = os.path.join(workspace_real, ".agentflow", "runtime", "kubernetes-exec")
    os.makedirs(script_dir, mode=0o700, exist_ok=True)
    script_dir_real = os.path.realpath(script_dir)
    if script_dir_real != workspace_real and not script_dir_real.startswith(workspace_real + os.sep):
        raise RuntimeError(f"exec script directory escapes workspace: {script_dir!r}")
    name = secrets.token_hex(16) + ".sh"
    script_path = os.path.join(script_dir_real, name)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(script_path, flags, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
    except BaseException:
        try:
            os.unlink(script_path)
        except OSError:
            pass
        raise
    return script_path, POD_EXEC_RUNTIME_DIR + "/" + name


def _workspace_dir(record: dict[str, Any]) -> str:
    for mount in record.get("mounts", []):
        if str(mount.get("target", "")).rstrip("/") == WORKSPACE_TARGET:
            source = str(mount.get("source", ""))
            if source:
                return source
    raise RuntimeError("Pod 挂载中没有 /workspace 挂载源")


def run_exec(
    settings: KubeSettings,
    argv: list[str],
    *,
    environ: Mapping[str, str] | None = None,
    stdin: Any = None,
    stdout: Any = None,
    stderr: Any = None,
) -> int:
    """Execute ``docker exec`` argv through ``kubectl exec``. Returns exit code."""
    try:
        request = parse_docker_exec_argv(argv, environ=environ)
    except ExecRequestError as exc:
        print(f"agentflow-kubernetes: {exc}", file=sys.stderr)
        return 2
    target_name = request.container
    container_name = "workspace"
    if is_browser_name(target_name):
        base = browser_base_name(target_name)
        container_name = "browser"
        pod = pod_name(base)
        expected_logical = base
    else:
        pod = pod_name(target_name)
        expected_logical = target_name
    try:
        pod_obj = get_pod(settings, pod)
    except Exception as exc:
        print(f"agentflow-kubernetes: {exc}", file=sys.stderr)
        return 1
    if pod_obj is None:
        print(f"Error response from daemon: No such container: {target_name}", file=sys.stderr)
        return 1
    try:
        record = verify_owned_pod(pod_obj, expected_logical)
    except OwnershipError as exc:
        print(f"agentflow-kubernetes: 拒绝执行：{exc}", file=sys.stderr)
        return 1
    platform_script = ""
    pod_script = ""
    if container_name == "workspace":
        try:
            script_text = build_exec_script(request)
            platform_script, pod_script = write_exec_script(_workspace_dir(record), script_text)
        except Exception as exc:
            print(f"agentflow-kubernetes: prepare exec script: {exc}", file=sys.stderr)
            return 1
    else:
        # The browser sidecar needs no script: commands run directly in its container.
        if not any(c.get("name") == "browser" for c in ((pod_obj.get("spec") or {}).get("containers") or [])):
            print(
                "agentflow-kubernetes: 工作区 Pod 未启用浏览器 sidecar（需配置 AGENTFLOW_BROWSER_IMAGE 并重建 Pod）",
                file=sys.stderr,
            )
            return 1

    kubectl_args: list[str] = ["-n", settings.namespace, "exec", pod, "-c", container_name]
    if request.interactive or request.tty:
        kubectl_args.append("-i")
    if request.tty:
        kubectl_args.append("-t")
    kubectl_args.append("--")
    if container_name == "workspace":
        kubectl_args.extend(["sh", pod_script])
    else:
        kubectl_args.extend(request.command)
    env = dict(os.environ)
    if settings.kubeconfig:
        env["KUBECONFIG"] = settings.kubeconfig
    try:
        proc = subprocess.run(
            [settings.kubectl, *kubectl_args],
            stdin=stdin,
            stdout=stdout,
            stderr=stderr,
            check=False,
            env=env,
        )
        return int(proc.returncode or 0)
    except FileNotFoundError:
        print(f"agentflow-kubernetes: kubectl executable not found: {settings.kubectl}", file=sys.stderr)
        return 1
    finally:
        if platform_script:
            try:
                os.unlink(platform_script)
            except OSError:
                pass


__all__ = [
    "EXEC_RUNTIME_DIR",
    "POD_EXEC_RUNTIME_DIR",
    "ExecRequest",
    "ExecRequestError",
    "build_exec_script",
    "parse_docker_exec_argv",
    "run_exec",
    "write_exec_script",
]