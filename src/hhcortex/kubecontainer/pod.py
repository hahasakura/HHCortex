"""Translate Docker ``create``/``run`` argv into a fixed workspace Pod template."""

from __future__ import annotations

import datetime
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from .names import (
    ANNOT_ENV,
    ANNOT_IMAGE,
    ANNOT_LABELS,
    ANNOT_LOGICAL_NAME,
    ANNOT_MOUNTS,
    ANNOT_STARTED_AT,
    LABEL_LOGICAL_NAME,
    LABEL_MANAGED_BY,
    LABEL_ROLE,
    MANAGED_BY_VALUE,
    ROLE_SANDBOX,
    is_logical_name,
    logical_name,
    pod_name,
)
from .settings import KubeSettings

RESIDENT_SCRIPT = "trap 'exit 0' TERM INT; while :; do sleep 3600 & wait $!; done"
WORKSPACE_TARGET = "/workspace"
_TMP_TARGET = "/tmp"
_DSHM_TARGET = "/dev/shm"

# Docker create/run options that take a following value argument.
_VALUE_OPTIONS = {
    "--name",
    "--label",
    "-l",
    "-e",
    "--env",
    "-v",
    "--volume",
    "--mount",
    "--entrypoint",
    "-u",
    "--user",
    "-w",
    "--workdir",
    "--network",
    "--net",
    "--cpus",
    "--memory",
    "--pids-limit",
    "--storage-opt",
    "--memory-swap",
    "--cpu-shares",
    "--ulimit",
    "--shm-size",
    "--tmpfs",
    "--add-host",
    "--cap-drop",
    "--security-opt",
    "--cgroupns",
    "--hostname",
    "--restart",
}
_BOOL_OPTIONS = {
    "--init",
    "--rm",
    "--privileged",
    "--read-only",
    "-d",
    "--detach",
    "-i",
    "--interactive",
    "-t",
    "--tty",
}
_LIMIT_OPTIONS = {
    "--cpus",
    "--memory",
    "--pids-limit",
    "--storage-opt",
    "--memory-swap",
    "--cpu-shares",
    "--ulimit",
}


class CreateSpecError(ValueError):
    """Unsupported or invalid Docker create/run arguments for Kubernetes."""


@dataclass
class Mount:
    source: str
    target: str
    read_only: bool = False


@dataclass
class CreateSpec:
    name: str = ""
    image: str = ""
    command: list[str] = field(default_factory=list)
    entrypoint: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    labels: dict[str, str] = field(default_factory=dict)
    mounts: list[Mount] = field(default_factory=list)
    workdir: str = WORKSPACE_TARGET
    user: str = ""
    network: str = ""
    privileged: bool = False
    read_only_root: bool = False
    tmpfs: list[str] = field(default_factory=list)
    limits: dict[str, str] = field(default_factory=dict)
    add_hosts: list[str] = field(default_factory=list)
    interactive: bool = False
    detach: bool = False
    rm: bool = False
    init: bool = False


def _parse_volume(raw: str, *, environ: Mapping[str, str]) -> Mount:
    parts = raw.split(":")
    if len(parts) < 2 or len(parts) > 3:
        raise CreateSpecError(f"invalid -v volume specification: {raw!r}")
    source, target = parts[0], parts[1]
    mode = parts[2] if len(parts) == 3 else ""
    if source == "":
        raise CreateSpecError(f"anonymous volume is not supported: {raw!r}")
    return Mount(source=source, target=target, read_only=("ro" in mode.split(",")))


def _parse_mount_flag(raw: str) -> Mount:
    fields: dict[str, str] = {}
    flags: set[str] = set()
    for item in raw.split(","):
        if "=" in item:
            key, value = item.split("=", 1)
            fields[key.strip()] = value.strip()
        elif item.strip():
            flags.add(item.strip())
    mount_type = fields.get("type", "bind")
    if mount_type not in ("bind", ""):
        raise CreateSpecError(f"Kubernetes 运行时只支持 bind 挂载，不支持 type={mount_type}")
    source = fields.get("src", fields.get("source", ""))
    target = fields.get("dst", fields.get("destination", fields.get("target", "")))
    if source == "" or target == "":
        raise CreateSpecError(f"invalid --mount specification: {raw!r}")
    read_only = "readonly" in flags or "ro" in flags or fields.get("readonly", "").lower() == "true"
    return Mount(source=source, target=target, read_only=read_only)


def _apply_option(spec: CreateSpec, option: str, value: str, environ: Mapping[str, str]) -> None:
    if option == "--name":
        spec.name = value.strip()
    elif option in ("--label", "-l"):
        key, sep, label_value = value.partition("=")
        if not key:
            raise CreateSpecError(f"invalid label: {value!r}")
        spec.labels[key] = label_value if sep else ""
    elif option in ("-e", "--env"):
        key, sep, env_value = value.partition("=")
        if not key:
            raise CreateSpecError(f"invalid environment entry: {value!r}")
        spec.env[key] = env_value if sep else str(environ.get(key, ""))
    elif option in ("-v", "--volume"):
        spec.mounts.append(_parse_volume(value, environ=environ))
    elif option == "--mount":
        spec.mounts.append(_parse_mount_flag(value))
    elif option == "--entrypoint":
        spec.entrypoint = [value]
    elif option in ("-u", "--user"):
        spec.user = value.strip()
    elif option in ("-w", "--workdir"):
        spec.workdir = value.strip() or WORKSPACE_TARGET
    elif option in ("--network", "--net"):
        spec.network = value.strip()
    elif option == "--tmpfs":
        spec.tmpfs.append(value)
    elif option == "--add-host":
        spec.add_hosts.append(value)
    elif option == "--shm-size":
        # Validated by fixed sidecar sizing; recorded for diagnostics only.
        spec.labels.setdefault("_shm_size", value)
    elif option in ("--cap-drop", "--security-opt", "--cgroupns", "--hostname", "--restart"):
        # Fixed by the Pod template; accepted for compatibility and ignored.
        return
    elif option in _LIMIT_OPTIONS:
        spec.limits[option] = value
    else:
        raise CreateSpecError(f"unsupported docker option: {option}")


def parse_docker_create_argv(
    argv: list[str], *, environ: Mapping[str, str] | None = None
) -> CreateSpec:
    """Parse argv *after* the ``create``/``run`` subcommand."""
    env = os.environ if environ is None else environ
    spec = CreateSpec()
    index = 0
    items = list(argv or [])
    while index < len(items):
        token = items[index]
        if token == "--":
            index += 1
            break
        if token.startswith("-") and token != "-":
            option, sep, inline_value = token.partition("=")
            if option in _BOOL_OPTIONS:
                if option in ("-i", "--interactive"):
                    spec.interactive = True
                elif option in ("-t", "--tty"):
                    pass
                elif option in ("-d", "--detach"):
                    spec.detach = True
                elif option == "--rm":
                    spec.rm = True
                elif option == "--init":
                    spec.init = True
                elif option == "--privileged":
                    spec.privileged = True
                elif option == "--read-only":
                    spec.read_only_root = True
                index += 1
                continue
            if option not in _VALUE_OPTIONS:
                # Combined short flags such as -it.
                if token.startswith("-") and not token.startswith("--") and len(token) > 2 and all(
                    ch in "dit" for ch in token[1:]
                ):
                    for ch in token[1:]:
                        if ch == "i":
                            spec.interactive = True
                        elif ch == "d":
                            spec.detach = True
                    index += 1
                    continue
                raise CreateSpecError(f"unsupported docker option: {token}")
            if sep:
                value = inline_value
            else:
                index += 1
                if index >= len(items):
                    raise CreateSpecError(f"docker option {option} requires a value")
                value = items[index]
            _apply_option(spec, option, value, env)
            index += 1
            continue
        break
    if index >= len(items):
        raise CreateSpecError("docker create requires an image")
    spec.image = items[index]
    spec.command = list(items[index + 1:])
    return spec


def source_subpath(source: str, settings: KubeSettings) -> str:
    """Convert a platform-side host path under the data root to a PVC subPath."""
    root = (settings.data_root or "").rstrip("/")
    if not source.startswith("/"):
        raise CreateSpecError(f"挂载源必须是绝对路径: {source!r}")
    if ".." in source.split("/"):
        raise CreateSpecError(f"挂载源不能包含 '..': {source!r}")
    normalized = source.rstrip("/")
    if normalized == root:
        raise CreateSpecError(f"挂载源不能是数据根目录本身: {source!r}")
    if not normalized.startswith(root + "/"):
        raise CreateSpecError(f"挂载源不在数据根 {root} 下: {source!r}")
    root_real = os.path.realpath(root)
    source_real = os.path.realpath(normalized)
    if source_real != root_real and not source_real.startswith(root_real + os.sep):
        raise CreateSpecError(f"挂载源解析后逃逸数据根: {source!r}")
    return normalized[len(root) + 1:]


def validate_datastore_mounts(mounts: list[Mount], settings: KubeSettings) -> None:
    seen_targets: set[str] = set()
    has_workspace = False
    for mount in mounts:
        if not mount.target.startswith("/"):
            raise CreateSpecError(f"挂载目标必须是绝对路径: {mount.target!r}")
        if mount.target in seen_targets:
            raise CreateSpecError(f"重复的挂载目标: {mount.target!r}")
        seen_targets.add(mount.target)
        source_subpath(mount.source, settings)
        if mount.target.rstrip("/") == WORKSPACE_TARGET:
            has_workspace = True
    if not has_workspace:
        raise CreateSpecError("工作区容器必须挂载 /workspace")


def validate_create_spec(spec: CreateSpec, settings: KubeSettings) -> None:
    if spec.name == "":
        raise CreateSpecError("docker create 缺少 --name")
    if not is_logical_name(spec.name):
        raise CreateSpecError(f"容器名必须为 {logical_name('')}* 形式: {spec.name!r}")
    if spec.image.strip() == "":
        raise CreateSpecError("docker create 缺少镜像")
    if spec.privileged:
        raise CreateSpecError("Kubernetes 运行时不支持 privileged 容器")
    if spec.read_only_root or spec.tmpfs:
        raise CreateSpecError("Kubernetes 运行时不支持 readOnlyRootFS/tmpfs")
    if spec.limits:
        options = ", ".join(sorted(spec.limits))
        raise CreateSpecError(
            f"Kubernetes 运行时由部署配置统一提供 CPU/内存/存储上限，不支持沙箱级资源参数: {options}"
        )
    if spec.network == "none":
        raise CreateSpecError("Kubernetes 运行时不支持 networkDisabled（--network none）")
    if spec.user not in ("", "0", "root", "0:0", "root:root"):
        raise CreateSpecError(f"Kubernetes 工作区容器固定以 root 运行，不支持 --user {spec.user!r}")
    validate_datastore_mounts(spec.mounts, settings)


def _browser_scale(environ: Mapping[str, str]) -> str:
    raw = (environ.get("AGENTFLOW_BROWSER_SCALE") or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return "2"
    if raw and 1 <= value <= 3:
        return str(int(value)) if value == int(value) else repr(value)
    return "2"


def _security_context() -> dict[str, Any]:
    return {
        "runAsUser": 0,
        "runAsGroup": 0,
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def build_pod_spec(
    spec: CreateSpec,
    settings: KubeSettings,
    *,
    environ: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Render the fixed workspace Pod manifest for ``spec``."""
    validate_create_spec(spec, settings)
    env_map = os.environ if environ is None else environ
    logical = spec.name
    volume_mounts: list[dict[str, Any]] = []
    volumes: list[dict[str, Any]] = []
    mount_annotation: list[dict[str, Any]] = []
    workspace_subpath = ""
    for mount in spec.mounts:
        subpath = source_subpath(mount.source, settings)
        volume_name = f"data-{len(volume_mounts)}"
        volumes.append(
            {
                "name": volume_name,
                "persistentVolumeClaim": {"claimName": settings.data_pvc},
            }
        )
        volume_mounts.append(
            {
                "name": volume_name,
                "mountPath": mount.target,
                "subPath": subpath,
                "readOnly": bool(mount.read_only),
            }
        )
        mount_annotation.append(
            {"source": mount.source, "target": mount.target, "readOnly": bool(mount.read_only)}
        )
        if mount.target.rstrip("/") == WORKSPACE_TARGET:
            workspace_subpath = subpath

    volume_mounts.append({"name": "tmp", "mountPath": _TMP_TARGET})
    volumes.append({"name": "tmp", "emptyDir": {"sizeLimit": "1Gi"}})

    workspace_env: dict[str, str] = {"HOME": WORKSPACE_TARGET}
    workspace_env.update(spec.env)
    env_list = [{"name": key, "value": value} for key, value in workspace_env.items()]

    containers: list[dict[str, Any]] = [
        {
            "name": "workspace",
            "image": spec.image,
            "workingDir": WORKSPACE_TARGET,
            "command": ["sh", "-c", RESIDENT_SCRIPT],
            "env": env_list,
            "securityContext": _security_context(),
            "resources": {
                "requests": {"cpu": settings.cpu_request, "memory": settings.memory_request},
                "limits": {"cpu": settings.cpu_limit, "memory": settings.memory_limit},
            },
            "volumeMounts": [dict(item) for item in volume_mounts],
        }
    ]

    if settings.browser_enabled and settings.browser_image:
        browser_mounts = [
            {
                "name": "workspace-data",
                "mountPath": WORKSPACE_TARGET,
                "subPath": workspace_subpath,
            },
            {"name": "tmp", "mountPath": _TMP_TARGET},
            {"name": "dshm", "mountPath": _DSHM_TARGET},
        ]
        volumes.append({"name": "dshm", "emptyDir": {"medium": "Memory", "sizeLimit": "512Mi"}})
        containers.append(
            {
                "name": "browser",
                "image": settings.browser_image,
                "workingDir": WORKSPACE_TARGET,
                "env": [
                    {"name": "AGENTFLOW_BROWSER_OUTPUT", "value": "/workspace/.agentflow/browser"},
                    {"name": "AGENTFLOW_BROWSER_SCALE", "value": _browser_scale(env_map)},
                ],
                "securityContext": _security_context(),
                "resources": {
                    "requests": {
                        "cpu": settings.browser_cpu_request,
                        "memory": settings.browser_memory_request,
                    },
                    "limits": {
                        "cpu": settings.browser_cpu_limit,
                        "memory": settings.browser_memory_limit,
                    },
                },
                "volumeMounts": browser_mounts,
            }
        )
        volumes.append(
            {
                "name": "workspace-data",
                "persistentVolumeClaim": {"claimName": settings.data_pvc},
            }
        )
        # The sidecar references source_subpath through the same PVC.
        containers[-1]["volumeMounts"][0]["subPath"] = workspace_subpath

    pod: dict[str, Any] = {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {
            "name": pod_name(logical),
            "namespace": settings.namespace,
            "labels": {
                LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                LABEL_ROLE: ROLE_SANDBOX,
                LABEL_LOGICAL_NAME: logical,
            },
            "annotations": {
                ANNOT_LOGICAL_NAME: logical,
                ANNOT_IMAGE: spec.image,
                ANNOT_MOUNTS: json.dumps(mount_annotation, ensure_ascii=False, separators=(",", ":")),
                ANNOT_LABELS: json.dumps(spec.labels, ensure_ascii=False, separators=(",", ":")),
                ANNOT_ENV: json.dumps(spec.env, ensure_ascii=False, separators=(",", ":")),
                ANNOT_STARTED_AT: datetime.datetime.now(datetime.UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        },
        "spec": {
            "restartPolicy": "Never",
            "automountServiceAccountToken": False,
            "enableServiceLinks": False,
            "terminationGracePeriodSeconds": 15,
            "containers": containers,
            "volumes": volumes,
        },
    }
    if settings.node_name:
        pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": settings.node_name}
    if settings.image_pull_secrets:
        pod["spec"]["imagePullSecrets"] = [{"name": name} for name in settings.image_pull_secrets]
    return pod


__all__ = [
    "RESIDENT_SCRIPT",
    "WORKSPACE_TARGET",
    "CreateSpec",
    "CreateSpecError",
    "Mount",
    "build_pod_spec",
    "parse_docker_create_argv",
    "source_subpath",
    "validate_create_spec",
    "validate_datastore_mounts",
]