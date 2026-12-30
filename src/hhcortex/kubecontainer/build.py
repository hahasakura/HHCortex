"""BuildKit Job state machine for custom sandbox images."""

from __future__ import annotations

import json
import os
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from .client import (
    KIND_ALREADY_EXISTS,
    KIND_NOT_FOUND,
    KubectlError,
    classify_error,
    run_kubectl,
)
from .names import (
    ANNOT_CONTEXT_SUBPATH,
    ANNOT_IMAGE,
    ANNOT_IMAGE_ID,
    LABEL_LOGICAL_NAME,
    LABEL_MANAGED_BY,
    LABEL_ROLE,
    MANAGED_BY_VALUE,
    ROLE_BUILD,
    job_name,
    safe_id,
)
from .pod import CreateSpecError, source_subpath
from .settings import BUILDKIT_CACHE_SUBPATH, KubeSettings

SCHEMA_KEY_CONTEXT = "context"


class BuildRequestError(ValueError):
    """Invalid or unsupported ``docker build`` arguments for Kubernetes."""


@dataclass
class BuildRequest:
    image: str = ""
    context_dir: str = ""
    extra: list[str] = field(default_factory=list)


def parse_docker_build_argv(argv: list[str]) -> BuildRequest:
    """Parse argv *after* the ``build`` subcommand (supports ``-t`` and context)."""
    items = list(argv or [])
    request = BuildRequest()
    context_dir = ""
    index = 0
    while index < len(items):
        token = items[index]
        if token in ("-t", "--tag"):
            index += 1
            if index >= len(items):
                raise BuildRequestError("docker build -t requires a value")
            request.image = items[index].strip()
        elif token.startswith("--tag="):
            request.image = token.split("=", 1)[1].strip()
        elif token.startswith("-"):
            raise BuildRequestError(
                f"Kubernetes 运行时构建 Job 不支持选项 {token}；"
                "浏览器镜像请预构建并通过 AGENTFLOW_BROWSER_IMAGE 配置"
            )
        else:
            if context_dir != "":
                raise BuildRequestError(f"docker build 只接受一个构建上下文: {token!r}")
            context_dir = token
        index += 1
    if request.image == "":
        raise BuildRequestError("docker build 缺少 -t 镜像名")
    if context_dir == "":
        raise BuildRequestError("docker build 缺少构建上下文目录")
    request.context_dir = context_dir
    return request


def _context_info(request: BuildRequest, settings: KubeSettings) -> tuple[str, str, str]:
    if not settings.build_repository:
        raise BuildRequestError("HHCORTEX_KUBE_BUILD_REPOSITORY 未配置，无法推送自定义沙箱镜像")
    try:
        subpath = source_subpath(request.context_dir, settings)
    except CreateSpecError as exc:
        raise BuildRequestError(
            f"Kubernetes 构建上下文必须位于数据 PVC（{settings.data_root}）下: {exc}"
        ) from exc
    image_id = safe_id(os.path.basename(subpath.rstrip("/"))) or "x"
    image_ref = f"{settings.build_repository}:{image_id}"
    return subpath, image_id, image_ref


def build_job_spec(
    settings: KubeSettings, *, image_id: str, context_subpath: str, image_ref: str
) -> dict[str, Any]:
    container: dict[str, Any] = {
        "name": "buildkit",
        "image": settings.buildkit_image,
        "command": ["buildctl-daemonless.sh"],
        "args": [
            "build",
            "--frontend",
            "dockerfile.v0",
            "--local",
            "context=/context",
            "--local",
            "dockerfile=/context",
            "--output",
            f"type=image,name={image_ref},push=true",
        ],
        "securityContext": {"privileged": True},
        "resources": {
            "requests": {"cpu": "500m", "memory": "1Gi"},
            "limits": {"cpu": "3", "memory": "3Gi"},
        },
        "volumeMounts": [
            {
                "name": "data",
                "mountPath": "/context",
                "readOnly": True,
                "subPath": context_subpath,
            },
            {
                "name": "data",
                "mountPath": "/var/lib/buildkit",
                "subPath": f"{BUILDKIT_CACHE_SUBPATH}/{image_id}",
            },
        ],
    }
    volumes: list[dict[str, Any]] = [
        {"name": "data", "persistentVolumeClaim": {"claimName": settings.data_pvc}}
    ]
    if settings.registry_secret:
        container["volumeMounts"].append(
            {"name": "registry", "mountPath": "/root/.docker", "readOnly": True}
        )
        volumes.append(
            {
                "name": "registry",
                "secret": {
                    "secretName": settings.registry_secret,
                    "items": [{"key": ".dockerconfigjson", "path": "config.json"}],
                },
            }
        )
    spec: dict[str, Any] = {
        "restartPolicy": "Never",
        "automountServiceAccountToken": False,
        "containers": [container],
        "volumes": volumes,
    }
    if settings.node_name:
        spec["nodeSelector"] = {"kubernetes.io/hostname": settings.node_name}
    if settings.image_pull_secrets:
        spec["imagePullSecrets"] = [{"name": name} for name in settings.image_pull_secrets]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": job_name(image_id),
            "namespace": settings.namespace,
            "labels": {
                LABEL_MANAGED_BY: MANAGED_BY_VALUE,
                LABEL_ROLE: ROLE_BUILD,
                LABEL_LOGICAL_NAME: image_id,
            },
            "annotations": {
                ANNOT_IMAGE: image_ref,
                ANNOT_IMAGE_ID: image_id,
                ANNOT_CONTEXT_SUBPATH: context_subpath,
            },
        },
        "spec": {
            "backoffLimit": 0,
            "activeDeadlineSeconds": int(settings.build_deadline),
            "template": {"metadata": {"labels": {LABEL_MANAGED_BY: MANAGED_BY_VALUE, LABEL_ROLE: ROLE_BUILD}}, "spec": spec},
        },
    }


def get_job(settings: KubeSettings, name: str) -> dict[str, Any] | None:
    proc = run_kubectl(
        settings,
        ["-n", settings.namespace, "get", "job", name, "-o", "json"],
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        kind = classify_error(text, proc.returncode)
        if kind == KIND_NOT_FOUND:
            return None
        raise KubectlError(
            kind,
            f"kubectl get job {name}: {text or f'exit status {proc.returncode}'}",
            stderr=text,
            returncode=proc.returncode,
        )
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise KubectlError("other", f"decode job {name}: {exc}") from exc
    return data if isinstance(data, dict) else None


def create_job(settings: KubeSettings, job: dict[str, Any], *, timeout: float = 30.0) -> str:
    """Create the Job. Returns ``"created"`` or ``"exists"`` on AlreadyExists."""
    proc = run_kubectl(
        settings,
        ["-n", settings.namespace, "create", "-f", "-", "-o", "json"],
        input_text=json.dumps(job),
        timeout=timeout,
        check=False,
    )
    if proc.returncode == 0:
        return "created"
    text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
    kind = classify_error(text, proc.returncode)
    if kind == KIND_ALREADY_EXISTS:
        return "exists"
    raise KubectlError(kind, f"create job: {text}", stderr=text, returncode=proc.returncode)


def delete_job(settings: KubeSettings, name: str, *, timeout: float = 30.0) -> None:
    run_kubectl(
        settings,
        [
            "-n",
            settings.namespace,
            "delete",
            "job",
            name,
            "--ignore-not-found=true",
            "--propagation-policy=Background",
        ],
        timeout=timeout,
        check=False,
    )


def job_logs(settings: KubeSettings, name: str, *, tail: int = 120) -> str:
    proc = run_kubectl(
        settings,
        ["-n", settings.namespace, "logs", f"job/{name}", "-c", "buildkit", f"--tail={tail}"],
        timeout=20.0,
        check=False,
    )
    return ((proc.stdout or "") + (proc.stderr or "")).strip()


def build_record_succeeded(settings: KubeSettings, image_ref: str) -> bool:
    """Whether a succeeded build record matches ``image_ref`` (cache probe)."""
    image_id = image_ref.rsplit(":", 1)[-1] if ":" in image_ref else image_ref
    try:
        job = get_job(settings, job_name(image_id))
    except KubectlError:
        return False
    if not job:
        return False
    status = job.get("status", {}) or {}
    if int(status.get("succeeded") or 0) < 1:
        return False
    annotations = (job.get("metadata", {}) or {}).get("annotations") or {}
    recorded = str(annotations.get(ANNOT_IMAGE) or "")
    return recorded == "" or recorded == image_ref


def _job_condition_ok(job: dict[str, Any], image_ref: str) -> bool:
    annotations = (job.get("metadata", {}) or {}).get("annotations") or {}
    recorded = str(annotations.get(ANNOT_IMAGE) or "")
    return recorded == "" or recorded == image_ref


def run_build(settings: KubeSettings, argv: list[str], *, sleep: Any = time.sleep) -> int:
    """Run the build state machine; returns a process exit code."""
    if settings.disable_custom_build:
        print(
            "agentflow-kubernetes: 自定义镜像构建已禁用（AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD=true）",
            file=sys.stderr,
        )
        return 1
    try:
        request = parse_docker_build_argv(argv)
        context_subpath, image_id, image_ref = _context_info(request, settings)
    except BuildRequestError as exc:
        print(f"agentflow-kubernetes: {exc}", file=sys.stderr)
        return 1
    name = job_name(image_id)
    created_here = False
    deadline = time.monotonic() + float(settings.build_deadline) + 120.0
    try:
        while True:
            try:
                job = get_job(settings, name)
            except KubectlError as exc:
                print(f"agentflow-kubernetes: 查询构建 Job {name} 失败: {exc}", file=sys.stderr)
                return 1
            if job is None:
                spec = build_job_spec(
                    settings,
                    image_id=image_id,
                    context_subpath=context_subpath,
                    image_ref=image_ref,
                )
                try:
                    outcome = create_job(settings, spec)
                except KubectlError as exc:
                    print(f"agentflow-kubernetes: 创建构建 Job {name} 失败: {exc}", file=sys.stderr)
                    return 1
                if outcome == "created":
                    created_here = True
                continue
            status = job.get("status", {}) or {}
            if int(status.get("succeeded") or 0) >= 1:
                if not _job_condition_ok(job, image_ref):
                    delete_job(settings, name)
                    continue
                print(image_ref)
                return 0
            if int(status.get("failed") or 0) >= 1:
                logs = job_logs(settings, name)
                if logs:
                    print(logs, file=sys.stderr)
                delete_job(settings, name)
                continue
            if time.monotonic() > deadline:
                delete_job(settings, name)
                print(f"agentflow-kubernetes: 构建 Job {name} 等待超时", file=sys.stderr)
                return 1
            sleep(settings.poll_interval)
    except KeyboardInterrupt:
        if created_here:
            delete_job(settings, name)
        return 130


__all__ = [
    "BuildRequest",
    "BuildRequestError",
    "build_job_spec",
    "build_record_succeeded",
    "create_job",
    "delete_job",
    "get_job",
    "job_logs",
    "parse_docker_build_argv",
    "run_build",
]