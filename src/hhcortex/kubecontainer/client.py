"""kubectl subprocess wrapper, error classification and Pod ownership checks."""

from __future__ import annotations

import json
import os
import subprocess
import time
from typing import Any

from .names import (
    ANNOT_ENV,
    ANNOT_IMAGE,
    ANNOT_LABELS,
    ANNOT_LOGICAL_NAME,
    ANNOT_MOUNTS,
    ANNOT_STARTED_AT,
    LABEL_MANAGED_BY,
    LABEL_ROLE,
    MANAGED_BY_VALUE,
    ROLE_SANDBOX,
)
from .settings import KubeSettings

KIND_NOT_FOUND = "not_found"
KIND_ALREADY_EXISTS = "already_exists"
KIND_FORBIDDEN = "forbidden"
KIND_UNAUTHORIZED = "unauthorized"
KIND_CONNECTION = "connection"
KIND_TIMEOUT = "timeout"
KIND_OTHER = "other"

_ERROR_MARKERS_CONNECTION = (
    "unable to connect to the server",
    "connection refused",
    "no such host",
    "dial tcp",
    "tls handshake",
    "connection reset",
    "service unavailable",
    "apiserver is not running",
)
_ERROR_MARKERS_TIMEOUT = (
    "context deadline exceeded",
    "client.timeout exceeded",
    "timed out waiting for the condition",
    "i/o timeout",
)


class KubectlError(RuntimeError):
    """Kubectl invocation failed with a classified error kind."""

    def __init__(self, kind: str, message: str, *, stderr: str = "", returncode: int = 1) -> None:
        super().__init__(message)
        self.kind = kind
        self.stderr = stderr
        self.returncode = returncode


class OwnershipError(RuntimeError):
    """The resource does not belong to this runtime or mismatches the logical name."""


def classify_error(text: str, returncode: int = 1) -> str:
    lowered = (text or "").lower()
    if "already exists" in lowered or "alreadyexists" in lowered:
        return KIND_ALREADY_EXISTS
    if "forbidden" in lowered:
        return KIND_FORBIDDEN
    if "unauthorized" in lowered or "must be logged in" in lowered or "invalid bearer token" in lowered:
        return KIND_UNAUTHORIZED
    if any(marker in lowered for marker in _ERROR_MARKERS_TIMEOUT):
        return KIND_TIMEOUT
    if any(marker in lowered for marker in _ERROR_MARKERS_CONNECTION):
        return KIND_CONNECTION
    if (
        "not found" in lowered
        or "notfound" in lowered
        or "no such object" in lowered
        or "no such container" in lowered
        or "no resources found" in lowered
    ):
        return KIND_NOT_FOUND
    return KIND_OTHER if returncode != 0 else KIND_OTHER


def _kubectl_env(settings: KubeSettings) -> dict[str, str]:
    env = dict(os.environ)
    if settings.kubeconfig:
        env["KUBECONFIG"] = settings.kubeconfig
    return env


def run_kubectl(
    settings: KubeSettings,
    args: list[str],
    *,
    input_text: str | None = None,
    timeout: float | None = None,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    argv = [settings.kubectl, *args]
    try:
        proc = subprocess.run(
            argv,
            input=input_text,
            stdin=None if input_text is not None else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
            env=_kubectl_env(settings),
        )
    except FileNotFoundError as exc:
        raise KubectlError(KIND_OTHER, f"kubectl executable not found: {settings.kubectl}") from exc
    except subprocess.TimeoutExpired as exc:
        raise KubectlError(KIND_TIMEOUT, f"kubectl {' '.join(args)} timed out after {timeout}s") from exc
    if proc.returncode != 0 and check:
        stderr = (proc.stderr or "").strip() or (proc.stdout or "").strip()
        kind = classify_error(stderr, proc.returncode)
        raise KubectlError(
            kind,
            f"kubectl {' '.join(args[:4])}: {stderr or f'exit status {proc.returncode}'}",
            stderr=stderr,
            returncode=proc.returncode,
        )
    return proc


def _ns_args(settings: KubeSettings, *rest: str) -> list[str]:
    return ["-n", settings.namespace, *rest]


def get_pod(settings: KubeSettings, name: str) -> dict[str, Any] | None:
    proc = run_kubectl(
        settings,
        _ns_args(settings, "get", "pod", name, "-o", "json"),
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
            f"kubectl get pod {name}: {text or f'exit status {proc.returncode}'}",
            stderr=text,
            returncode=proc.returncode,
        )
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise KubectlError(KIND_OTHER, f"decode pod {name}: {exc}") from exc
    return data if isinstance(data, dict) else None


def list_pods(settings: KubeSettings, *, role: str = ROLE_SANDBOX) -> list[dict[str, Any]]:
    selector = f"{LABEL_MANAGED_BY}={MANAGED_BY_VALUE},{LABEL_ROLE}={role}"
    proc = run_kubectl(
        settings,
        _ns_args(settings, "get", "pods", "-l", selector, "-o", "json"),
        timeout=15.0,
        check=False,
    )
    if proc.returncode != 0:
        text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        kind = classify_error(text, proc.returncode)
        if kind == KIND_NOT_FOUND:
            return []
        raise KubectlError(
            kind,
            f"kubectl get pods -l {selector}: {text or f'exit status {proc.returncode}'}",
            stderr=text,
            returncode=proc.returncode,
        )
    try:
        data = json.loads(proc.stdout or "{}")
    except ValueError as exc:
        raise KubectlError(KIND_OTHER, f"decode pod list: {exc}") from exc
    items = data.get("items", []) if isinstance(data, dict) else []
    return [item for item in items if isinstance(item, dict)]


def create_pod(settings: KubeSettings, pod: dict[str, Any], *, timeout: float = 30.0) -> dict[str, Any]:
    proc = run_kubectl(
        settings,
        _ns_args(settings, "create", "-f", "-", "-o", "json"),
        input_text=json.dumps(pod),
        timeout=timeout,
        check=False,
    )
    if proc.returncode != 0:
        text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        kind = classify_error(text, proc.returncode)
        raise KubectlError(
            kind,
            f"create pod {pod.get('metadata', {}).get('name', '')}: {text}",
            stderr=text,
            returncode=proc.returncode,
        )
    try:
        return json.loads(proc.stdout or "{}")
    except ValueError:
        return {}


def delete_pod(settings: KubeSettings, name: str, *, timeout: float | None = None) -> None:
    wait_seconds = max(1, round(timeout if timeout is not None else settings.rm_timeout))
    proc = run_kubectl(
        settings,
        _ns_args(
            settings,
            "delete",
            "pod",
            name,
            "--ignore-not-found=true",
            "--wait=true",
            f"--timeout={wait_seconds}s",
        ),
        timeout=wait_seconds + 10.0,
        check=False,
    )
    if proc.returncode != 0:
        text = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()
        kind = classify_error(text, proc.returncode)
        raise KubectlError(
            kind,
            f"delete pod {name}: {text or f'exit status {proc.returncode}'}",
            stderr=text,
            returncode=proc.returncode,
        )


def patch_pod_annotations(
    settings: KubeSettings, name: str, annotations: dict[str, str | None]
) -> None:
    payload = json.dumps({"metadata": {"annotations": annotations}})
    run_kubectl(
        settings,
        _ns_args(settings, "patch", "pod", name, "--type", "merge", "-p", payload),
        timeout=15.0,
    )


def pod_container_status(pod: dict[str, Any], container: str) -> dict[str, Any]:
    for item in (pod.get("status", {}) or {}).get("containerStatuses", []) or []:
        if isinstance(item, dict) and item.get("name") == container:
            return item
    return {}


def pod_workspace_ready(pod: dict[str, Any] | None) -> bool:
    if not isinstance(pod, dict):
        return False
    if (pod.get("status", {}) or {}).get("phase") != "Running":
        return False
    status = pod_container_status(pod, "workspace")
    if not status:
        return False
    state = status.get("state", {}) or {}
    running = state.get("running")
    is_running = running is not None and running is not False
    return bool(is_running) and bool(status.get("ready", True))


def pod_waiting_reason(pod: dict[str, Any] | None) -> str:
    if not isinstance(pod, dict):
        return ""
    status = pod.get("status", {}) or {}
    reasons: list[str] = []
    for item in status.get("containerStatuses", []) or []:
        waiting = ((item or {}).get("state", {}) or {}).get("waiting") or {}
        reason = waiting.get("reason") or ""
        message = waiting.get("message") or ""
        if reason:
            reasons.append(f"{reason}: {message}" if message else reason)
    if not reasons:
        for cond in status.get("conditions", []) or []:
            if cond.get("status") != "True" and cond.get("reason"):
                reasons.append(str(cond.get("reason")))
    return "; ".join(dict.fromkeys(reasons))


def wait_pod_ready(
    settings: KubeSettings, name: str, *, timeout: float | None = None, poll: float = 0.5
) -> dict[str, Any]:
    deadline = time.monotonic() + (settings.wait_ready_timeout if timeout is None else timeout)
    while True:
        pod = get_pod(settings, name)
        if pod is None:
            raise KubectlError(KIND_NOT_FOUND, f"Pod {name} 已不存在")
        if pod_workspace_ready(pod):
            return pod
        phase = str((pod.get("status", {}) or {}).get("phase") or "")
        reason = pod_waiting_reason(pod)
        if phase in ("Failed", "Succeeded"):
            detail = reason or phase
            raise KubectlError(KIND_OTHER, f"Pod {name} 已结束（{phase}）: {detail}")
        if time.monotonic() >= deadline:
            detail = f"{phase or 'Pending'}" + (f"（{reason}）" if reason else "")
            raise KubectlError(
                KIND_TIMEOUT,
                f"Pod {name} 未在超时时间内 Ready: {detail}",
            )
        time.sleep(max(poll, 0.05))


def _parse_mounts(annotations: dict[str, Any]) -> list[dict[str, Any]]:
    raw = annotations.get(ANNOT_MOUNTS, "[]")
    if isinstance(raw, str):
        try:
            value = json.loads(raw or "[]")
        except ValueError as exc:
            raise OwnershipError(f"Pod 挂载注解无法解析: {exc}") from exc
    else:
        value = raw
    if not isinstance(value, list):
        raise OwnershipError("Pod 挂载注解不是列表")
    mounts: list[dict[str, Any]] = []
    for item in value:
        if not isinstance(item, dict):
            raise OwnershipError("Pod 挂载项不是对象")
        source = str(item.get("source", "") or "")
        target = str(item.get("target", "") or "")
        if not source.startswith("/") or not target.startswith("/"):
            raise OwnershipError("Pod 挂载源或目标不是绝对路径")
        mounts.append({"source": source, "target": target, "readOnly": bool(item.get("readOnly", False))})
    return mounts


def _parse_json_annotation(annotations: dict[str, Any], key: str, default: Any) -> Any:
    raw = annotations.get(key)
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(str(raw))
    except ValueError as exc:
        raise OwnershipError(f"Pod 注解 {key} 无法解析: {exc}") from exc


def verify_owned_pod(pod: Any, expected_logical: str = "") -> dict[str, Any]:
    """Validate ownership labels/annotations and return the parsed runtime record.

    Raises :class:`OwnershipError` when any check fails; never treat mismatched
    resources as belonging to this logical sandbox.
    """
    if not isinstance(pod, dict):
        raise OwnershipError("Pod 数据无效")
    meta = pod.get("metadata", {}) or {}
    labels = meta.get("labels", {}) or {}
    annotations = meta.get("annotations", {}) or {}
    if labels.get(LABEL_MANAGED_BY) != MANAGED_BY_VALUE:
        raise OwnershipError(
            f"Pod 不属于 {MANAGED_BY_VALUE}（{LABEL_MANAGED_BY}={labels.get(LABEL_MANAGED_BY)!r}）"
        )
    if labels.get(LABEL_ROLE) != ROLE_SANDBOX:
        raise OwnershipError(f"Pod 角色不是 sandbox（{LABEL_ROLE}={labels.get(LABEL_ROLE)!r}）")
    raw_logical = str(annotations.get(ANNOT_LOGICAL_NAME) or "").strip()
    if raw_logical == "":
        raise OwnershipError("Pod 缺少逻辑名注解")
    if expected_logical:
        want = expected_logical.strip().lstrip("/")
        if raw_logical.lstrip("/") != want:
            raise OwnershipError(f"逻辑名不匹配: 期望 {want!r}，实际 {raw_logical!r}")
    mounts = _parse_mounts(annotations)
    labels_value = _parse_json_annotation(annotations, ANNOT_LABELS, {})
    env_value = _parse_json_annotation(annotations, ANNOT_ENV, {})
    return {
        "pod_name": str(meta.get("name") or ""),
        "logical_name": raw_logical,
        "image": str(annotations.get(ANNOT_IMAGE) or ""),
        "mounts": mounts,
        "labels": labels_value if isinstance(labels_value, dict) else {},
        "env": env_value if isinstance(env_value, dict) else {},
        "started_at": str(annotations.get(ANNOT_STARTED_AT) or ""),
        "annotations": annotations,
    }


__all__ = [
    "KIND_ALREADY_EXISTS",
    "KIND_CONNECTION",
    "KIND_FORBIDDEN",
    "KIND_NOT_FOUND",
    "KIND_OTHER",
    "KIND_TIMEOUT",
    "KIND_UNAUTHORIZED",
    "KubectlError",
    "OwnershipError",
    "classify_error",
    "create_pod",
    "delete_pod",
    "get_pod",
    "list_pods",
    "patch_pod_annotations",
    "pod_container_status",
    "pod_waiting_reason",
    "pod_workspace_ready",
    "run_kubectl",
    "verify_owned_pod",
    "wait_pod_ready",
]