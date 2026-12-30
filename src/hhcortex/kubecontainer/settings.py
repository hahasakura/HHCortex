"""Kubernetes adapter settings loaded from ``HHCORTEX_KUBE_*`` environment."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

ENV_NAMESPACE = "HHCORTEX_KUBE_NAMESPACE"
ENV_DATA_PVC = "HHCORTEX_KUBE_DATA_PVC"
ENV_DATA_ROOT = "HHCORTEX_KUBE_DATA_ROOT"
ENV_NODE_NAME = "HHCORTEX_KUBE_NODE_NAME"
ENV_KUBECTL = "HHCORTEX_KUBE_KUBECTL"
ENV_KUBECONFIG = "HHCORTEX_KUBE_KUBECONFIG"
ENV_WAIT_READY_TIMEOUT = "HHCORTEX_KUBE_WAIT_READY_TIMEOUT"
ENV_RM_TIMEOUT = "HHCORTEX_KUBE_RM_TIMEOUT"
ENV_CPU_REQUEST = "HHCORTEX_KUBE_CPU_REQUEST"
ENV_CPU_LIMIT = "HHCORTEX_KUBE_CPU_LIMIT"
ENV_MEMORY_REQUEST = "HHCORTEX_KUBE_MEMORY_REQUEST"
ENV_MEMORY_LIMIT = "HHCORTEX_KUBE_MEMORY_LIMIT"
ENV_BROWSER_CPU_REQUEST = "HHCORTEX_KUBE_BROWSER_CPU_REQUEST"
ENV_BROWSER_CPU_LIMIT = "HHCORTEX_KUBE_BROWSER_CPU_LIMIT"
ENV_BROWSER_MEMORY_REQUEST = "HHCORTEX_KUBE_BROWSER_MEMORY_REQUEST"
ENV_BROWSER_MEMORY_LIMIT = "HHCORTEX_KUBE_BROWSER_MEMORY_LIMIT"
ENV_BUILD_REPOSITORY = "HHCORTEX_KUBE_BUILD_REPOSITORY"
ENV_BUILDKIT_IMAGE = "HHCORTEX_KUBE_BUILDKIT_IMAGE"
ENV_REGISTRY_SECRET = "HHCORTEX_KUBE_REGISTRY_SECRET"
ENV_IMAGE_PULL_SECRETS = "HHCORTEX_KUBE_IMAGE_PULL_SECRETS"
ENV_TRUSTED_IMAGE_PREFIXES = "HHCORTEX_KUBE_TRUSTED_IMAGE_PREFIXES"
ENV_POLL_INTERVAL = "HHCORTEX_KUBE_POLL_INTERVAL"
ENV_BUILD_DEADLINE = "HHCORTEX_KUBE_BUILD_DEADLINE"
ENV_DISABLE_CUSTOM_BUILD = "AGENTFLOW_KUBE_DISABLE_CUSTOM_BUILD"
ENV_BROWSER_IMAGE = "AGENTFLOW_BROWSER_IMAGE"
ENV_BROWSER = "AGENTFLOW_BROWSER"
ENV_ISOLATED_IMAGE = "AGENTFLOW_ISOLATED_IMAGE"
ENV_BROWSER_CPU_REQUEST_FALLBACK = ENV_BROWSER_CPU_REQUEST

DEFAULT_DATA_PVC = "hhcortex-data"
DEFAULT_DATA_ROOT = "/data"
DEFAULT_KUBECTL = "kubectl"
DEFAULT_WAIT_READY_TIMEOUT = 180.0
DEFAULT_RM_TIMEOUT = 45.0
DEFAULT_CPU_REQUEST = "250m"
DEFAULT_CPU_LIMIT = "2"
DEFAULT_MEMORY_REQUEST = "256Mi"
DEFAULT_MEMORY_LIMIT = "4Gi"
DEFAULT_BROWSER_CPU_REQUEST = "100m"
DEFAULT_BROWSER_CPU_LIMIT = "1"
DEFAULT_BROWSER_MEMORY_REQUEST = "256Mi"
DEFAULT_BROWSER_MEMORY_LIMIT = "2Gi"
DEFAULT_BUILDKIT_IMAGE = "docker.m.daocloud.io/moby/buildkit:v0.20.2"
DEFAULT_POLL_INTERVAL = 2.0
DEFAULT_BUILD_DEADLINE = 2400
DEFAULT_REGISTRY_SECRET = "hhcortex-registry-push"
DEFAULT_IMAGE_PULL_SECRETS = "hhcortex-registry"
SERVICEACCOUNT_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
BUILDKIT_CACHE_SUBPATH = "buildkit-cache"


class KubeSettingsError(ValueError):
    """Invalid or missing Kubernetes adapter configuration."""


def _env(environ: Mapping[str, str], key: str) -> str:
    return (environ.get(key) or "").strip()


def parse_duration_seconds(raw: str, default: float) -> float:
    """Parse ``180s`` / ``5m`` / ``1.5s`` or a bare number of seconds."""
    text = (raw or "").strip().lower()
    if text == "":
        return default
    multiplier = 1.0
    if text.endswith("ms"):
        multiplier = 0.001
        text = text[:-2]
    elif text.endswith("s"):
        text = text[:-1]
    elif text.endswith("m"):
        multiplier = 60.0
        text = text[:-1]
    elif text.endswith("h"):
        multiplier = 3600.0
        text = text[:-1]
    try:
        value = float(text)
    except ValueError as exc:
        raise KubeSettingsError(f"invalid duration {raw!r}") from exc
    if value < 0:
        raise KubeSettingsError(f"invalid duration {raw!r}")
    return value * multiplier


def _split_csv(raw: str) -> tuple[str, ...]:
    return tuple(item.strip() for item in (raw or "").split(",") if item.strip())


def _default_namespace(environ: Mapping[str, str]) -> str:
    namespace = _env(environ, ENV_NAMESPACE)
    if namespace:
        return namespace
    try:
        with open(SERVICEACCOUNT_NAMESPACE_FILE, encoding="utf-8") as handle:
            return handle.read().strip()
    except OSError:
        return ""


def _default_trusted_prefixes(environ: Mapping[str, str]) -> tuple[str, ...]:
    prefixes: list[str] = []
    for key in (ENV_ISOLATED_IMAGE, ENV_BROWSER_IMAGE):
        value = _env(environ, key)
        if value:
            prefixes.append(value)
    prefixes.extend(_split_csv(_env(environ, ENV_TRUSTED_IMAGE_PREFIXES)))
    return tuple(dict.fromkeys(prefixes))


def _browser_enabled(environ: Mapping[str, str]) -> bool:
    if _env(environ, ENV_BROWSER).lower() == "off":
        return False
    return _env(environ, ENV_BROWSER_IMAGE) != ""


@dataclass(frozen=True)
class KubeSettings:
    namespace: str = ""
    data_pvc: str = DEFAULT_DATA_PVC
    data_root: str = DEFAULT_DATA_ROOT
    node_name: str = ""
    kubectl: str = DEFAULT_KUBECTL
    kubeconfig: str = ""
    wait_ready_timeout: float = DEFAULT_WAIT_READY_TIMEOUT
    rm_timeout: float = DEFAULT_RM_TIMEOUT
    cpu_request: str = DEFAULT_CPU_REQUEST
    cpu_limit: str = DEFAULT_CPU_LIMIT
    memory_request: str = DEFAULT_MEMORY_REQUEST
    memory_limit: str = DEFAULT_MEMORY_LIMIT
    browser_cpu_request: str = DEFAULT_BROWSER_CPU_REQUEST
    browser_cpu_limit: str = DEFAULT_BROWSER_CPU_LIMIT
    browser_memory_request: str = DEFAULT_BROWSER_MEMORY_REQUEST
    browser_memory_limit: str = DEFAULT_BROWSER_MEMORY_LIMIT
    build_repository: str = ""
    buildkit_image: str = DEFAULT_BUILDKIT_IMAGE
    registry_secret: str = DEFAULT_REGISTRY_SECRET
    image_pull_secrets: tuple[str, ...] = (DEFAULT_IMAGE_PULL_SECRETS,)
    trusted_image_prefixes: tuple[str, ...] = ()
    poll_interval: float = DEFAULT_POLL_INTERVAL
    build_deadline: int = DEFAULT_BUILD_DEADLINE
    disable_custom_build: bool = False
    browser_image: str = ""
    browser_enabled: bool = False

    def validate(self) -> None:
        if not self.namespace:
            raise KubeSettingsError(
                f"{ENV_NAMESPACE} 未设置（且无法读取 ServiceAccount 命名空间）"
            )
        if not self.data_pvc:
            raise KubeSettingsError(f"{ENV_DATA_PVC} 不能为空")
        if not self.data_root or not self.data_root.startswith("/"):
            raise KubeSettingsError(f"{ENV_DATA_ROOT} 必须是绝对路径: {self.data_root!r}")
        if not self.kubectl:
            raise KubeSettingsError(f"{ENV_KUBECTL} 不能为空")
        if self.wait_ready_timeout <= 0:
            raise KubeSettingsError(f"{ENV_WAIT_READY_TIMEOUT} 必须大于 0")
        if self.rm_timeout <= 0:
            raise KubeSettingsError(f"{ENV_RM_TIMEOUT} 必须大于 0")
        if self.poll_interval <= 0:
            raise KubeSettingsError(f"{ENV_POLL_INTERVAL} 必须大于 0")

    def is_trusted_image(self, image: str) -> bool:
        ref = (image or "").strip()
        if not ref:
            return False
        return any(ref.startswith(prefix) for prefix in self.trusted_image_prefixes)


def load_settings(environ: Mapping[str, str] | None = None) -> KubeSettings:
    env = os.environ if environ is None else environ
    build_repository = _env(env, ENV_BUILD_REPOSITORY).rstrip("/")
    settings = KubeSettings(
        namespace=_default_namespace(env),
        data_pvc=_env(env, ENV_DATA_PVC) or DEFAULT_DATA_PVC,
        data_root=(_env(env, ENV_DATA_ROOT) or DEFAULT_DATA_ROOT).rstrip("/") or "/",
        node_name=_env(env, ENV_NODE_NAME),
        kubectl=_env(env, ENV_KUBECTL) or DEFAULT_KUBECTL,
        kubeconfig=_env(env, ENV_KUBECONFIG),
        wait_ready_timeout=parse_duration_seconds(
            _env(env, ENV_WAIT_READY_TIMEOUT), DEFAULT_WAIT_READY_TIMEOUT
        ),
        rm_timeout=parse_duration_seconds(_env(env, ENV_RM_TIMEOUT), DEFAULT_RM_TIMEOUT),
        cpu_request=_env(env, ENV_CPU_REQUEST) or DEFAULT_CPU_REQUEST,
        cpu_limit=_env(env, ENV_CPU_LIMIT) or DEFAULT_CPU_LIMIT,
        memory_request=_env(env, ENV_MEMORY_REQUEST) or DEFAULT_MEMORY_REQUEST,
        memory_limit=_env(env, ENV_MEMORY_LIMIT) or DEFAULT_MEMORY_LIMIT,
        browser_cpu_request=_env(env, ENV_BROWSER_CPU_REQUEST) or DEFAULT_BROWSER_CPU_REQUEST,
        browser_cpu_limit=_env(env, ENV_BROWSER_CPU_LIMIT) or DEFAULT_BROWSER_CPU_LIMIT,
        browser_memory_request=_env(env, ENV_BROWSER_MEMORY_REQUEST) or DEFAULT_BROWSER_MEMORY_REQUEST,
        browser_memory_limit=_env(env, ENV_BROWSER_MEMORY_LIMIT) or DEFAULT_BROWSER_MEMORY_LIMIT,
        build_repository=build_repository,
        buildkit_image=_env(env, ENV_BUILDKIT_IMAGE) or DEFAULT_BUILDKIT_IMAGE,
        registry_secret=_env(env, ENV_REGISTRY_SECRET) or DEFAULT_REGISTRY_SECRET,
        image_pull_secrets=_split_csv(_env(env, ENV_IMAGE_PULL_SECRETS)) or (DEFAULT_IMAGE_PULL_SECRETS,),
        trusted_image_prefixes=_default_trusted_prefixes(env),
        poll_interval=parse_duration_seconds(_env(env, ENV_POLL_INTERVAL), DEFAULT_POLL_INTERVAL),
        build_deadline=int(parse_duration_seconds(_env(env, ENV_BUILD_DEADLINE), DEFAULT_BUILD_DEADLINE)),
        disable_custom_build=_env(env, ENV_DISABLE_CUSTOM_BUILD).lower() in ("1", "true", "yes"),
        browser_image=_env(env, ENV_BROWSER_IMAGE),
        browser_enabled=_browser_enabled(env),
    )
    return settings


__all__ = [
    "BUILDKIT_CACHE_SUBPATH",
    "KubeSettings",
    "KubeSettingsError",
    "load_settings",
    "parse_duration_seconds",
]