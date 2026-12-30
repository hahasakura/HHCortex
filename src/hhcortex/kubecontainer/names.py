"""Stable resource naming and label/annotation keys for the Kubernetes runtime."""

from __future__ import annotations

LABEL_MANAGED_BY = "hhcortex.dev/managed-by"
MANAGED_BY_VALUE = "hhcortex-runtime"
LABEL_ROLE = "hhcortex.dev/role"
ROLE_SANDBOX = "sandbox"
ROLE_BUILD = "build"
LABEL_LOGICAL_NAME = "hhcortex.dev/logical-name"

ANNOT_LOGICAL_NAME = "hhcortex.dev/logical-name"
ANNOT_IMAGE = "hhcortex.dev/image"
ANNOT_IMAGE_ID = "hhcortex.dev/image-id"
ANNOT_MOUNTS = "hhcortex.dev/mounts"
ANNOT_LABELS = "hhcortex.dev/labels"
ANNOT_ENV = "hhcortex.dev/env"
ANNOT_STARTED_AT = "hhcortex.dev/started-at"
ANNOT_BROWSER_BINDING = "hhcortex.dev/browser-binding"
ANNOT_CONTEXT_SUBPATH = "hhcortex.dev/context-subpath"

DOCKER_SANDBOX_PREFIX = "agentflow-"
POD_PREFIX = "hh-sbx-"
JOB_PREFIX = "hh-bld-"
BROWSER_SUFFIX = "-browser"
LEGACY_SCRIPT_SUFFIX = "-scripts"
TEMP_IMAGE_PREFIX = "agentflow-tmp-"
BUILT_IMAGE_PREFIX = "agentflow-img-"

_MAX_SAFE_ID = 48


def safe_id(value: str) -> str:
    """Lowercase ASCII letters, digits and hyphens, capped at 48 chars."""
    out: list[str] = []
    for ch in (value or "").lower():
        if "a" <= ch <= "z" or "0" <= ch <= "9" or ch == "-":
            out.append(ch)
    return "".join(out)[:_MAX_SAFE_ID]


def _dns_segment(value: str) -> str:
    text = safe_id(value).strip("-")
    return text or "x"


def logical_name(sandbox_id: str) -> str:
    """Logical container name shared with the Docker driver (``agentflow-<id>``)."""
    return DOCKER_SANDBOX_PREFIX + (sandbox_id or "")


def logical_stem(name: str) -> str:
    """Strip the ``agentflow-`` prefix from a logical container name."""
    text = (name or "").strip().lstrip("/")
    if text.startswith(DOCKER_SANDBOX_PREFIX):
        return text[len(DOCKER_SANDBOX_PREFIX):]
    return text


def is_logical_name(name: str) -> bool:
    return (name or "").strip().lstrip("/").startswith(DOCKER_SANDBOX_PREFIX)


def is_browser_name(name: str) -> bool:
    return (name or "").strip().lstrip("/").endswith(BROWSER_SUFFIX)


def browser_base_name(name: str) -> str:
    text = (name or "").strip().lstrip("/")
    if text.endswith(BROWSER_SUFFIX):
        return text[: -len(BROWSER_SUFFIX)]
    return text


def pod_name_for_stem(stem: str) -> str:
    return POD_PREFIX + _dns_segment(stem)


def pod_name(name: str) -> str:
    """Map a logical container name (or stem) to its workspace Pod name."""
    stem = logical_stem(name)
    if stem == (name or "").strip().lstrip("/") and stem.startswith(POD_PREFIX):
        return stem
    return pod_name_for_stem(stem)


def job_name(image_id: str) -> str:
    return JOB_PREFIX + _dns_segment(image_id)


def image_id_from_job(name: str) -> str:
    text = (name or "").strip().lstrip("/")
    if text.startswith(JOB_PREFIX):
        return text[len(JOB_PREFIX):]
    return text


def is_managed_job_name(name: str) -> bool:
    return (name or "").strip().lstrip("/").startswith(JOB_PREFIX)


__all__ = [
    "ANNOT_BROWSER_BINDING",
    "ANNOT_CONTEXT_SUBPATH",
    "ANNOT_ENV",
    "ANNOT_IMAGE",
    "ANNOT_IMAGE_ID",
    "ANNOT_LABELS",
    "ANNOT_LOGICAL_NAME",
    "ANNOT_MOUNTS",
    "ANNOT_STARTED_AT",
    "BROWSER_SUFFIX",
    "BUILT_IMAGE_PREFIX",
    "DOCKER_SANDBOX_PREFIX",
    "JOB_PREFIX",
    "LABEL_LOGICAL_NAME",
    "LABEL_MANAGED_BY",
    "LABEL_ROLE",
    "LEGACY_SCRIPT_SUFFIX",
    "MANAGED_BY_VALUE",
    "POD_PREFIX",
    "ROLE_BUILD",
    "ROLE_SANDBOX",
    "TEMP_IMAGE_PREFIX",
    "browser_base_name",
    "image_id_from_job",
    "is_browser_name",
    "is_logical_name",
    "is_managed_job_name",
    "job_name",
    "logical_name",
    "logical_stem",
    "pod_name",
    "pod_name_for_stem",
    "safe_id",
]