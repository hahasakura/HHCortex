"""Restore Docker-inspect shaped data from workspace Pods and annotations."""

from __future__ import annotations

import hashlib
from typing import Any

from .client import pod_workspace_ready
from .names import ANNOT_BROWSER_BINDING, browser_base_name

DOCKER_SANDBOX_LIMITS_LABEL = "agentflow.sandbox-limits"
BROWSER_RUN_LABEL = "agentflow.browser.run"
BROWSER_OWNER_LABEL = "agentflow.browser.owner"


def container_id(name: str) -> str:
    """Deterministic 64-hex id (Docker container ids are 64-hex strings)."""
    return hashlib.sha256(("hhcortex:" + (name or "")).encode("utf-8")).hexdigest()


def image_id(image_ref: str) -> str:
    return "sha256:" + hashlib.sha256(("image:" + (image_ref or "")).encode("utf-8")).hexdigest()


def docker_inspect_data(pod: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Build the Docker inspect JSON object for an owned workspace Pod."""
    logical = record["logical_name"]
    image_ref = record["image"]
    status = pod.get("status", {}) or {}
    phase = str(status.get("phase") or "")
    running = pod_workspace_ready(pod)
    labels = {str(key): str(value) for key, value in (record.get("labels") or {}).items()}
    labels.setdefault(DOCKER_SANDBOX_LIMITS_LABEL, "")
    mounts = [
        {
            "Type": "bind",
            "Source": item["source"],
            "Destination": item["target"],
            "RW": not bool(item["readOnly"]),
            "Propagation": "rprivate",
        }
        for item in record.get("mounts", [])
    ]
    if running:
        state = "running"
    elif phase in ("Failed", "Succeeded"):
        state = "exited"
    else:
        state = "created"
    env_lines = [f"{key}={value}" for key, value in (record.get("env") or {}).items()]
    return {
        "Id": container_id(logical),
        "Name": "/" + logical.lstrip("/"),
        "Image": image_id(image_ref),
        "State": {
            "Status": state,
            "Running": running,
            "StartedAt": record.get("started_at") or "",
        },
        "Config": {
            "Image": image_ref,
            "User": "",
            "Labels": labels,
            "Entrypoint": None,
            "Env": env_lines,
        },
        "HostConfig": {
            "Privileged": False,
            "CgroupnsMode": "",
            "NanoCpus": 0,
            "Memory": 0,
            "PidsLimit": 0,
            "StorageOpt": {},
        },
        "Mounts": mounts,
        "NetworkSettings": {"Networks": {}},
    }


def browser_binding(base_pod: dict[str, Any]) -> str:
    annotations = ((base_pod.get("metadata", {}) or {}).get("annotations") or {})
    return str(annotations.get(ANNOT_BROWSER_BINDING) or "")


def browser_inspect_data(
    base_pod: dict[str, Any], record: dict[str, Any], browser_image: str
) -> dict[str, Any]:
    """Build inspect data for the ``<base>-browser`` sidecar view of a Pod."""
    logical = record["logical_name"]
    binding = browser_binding(base_pod)
    browser_name = logical + "-browser"
    running = bool(binding) and pod_workspace_ready(base_pod)
    return {
        "Id": container_id(browser_name),
        "Name": "/" + browser_name,
        "Image": image_id(browser_image),
        "State": {
            "Status": "running" if running else "created",
            "Running": running,
            "StartedAt": record.get("started_at") or "",
        },
        "Config": {
            "Image": browser_image if binding else "",
            "User": "",
            "Labels": {
                BROWSER_RUN_LABEL: binding,
                BROWSER_OWNER_LABEL: logical,
            },
            "Entrypoint": None,
            "Env": [],
        },
        "HostConfig": {
            "Privileged": False,
            "CgroupnsMode": "",
            "NanoCpus": 0,
            "Memory": 0,
            "PidsLimit": 0,
            "StorageOpt": {},
        },
        "Mounts": [],
        "NetworkSettings": {"Networks": {}},
    }


def browser_name_from(base: str) -> str:
    return browser_base_name(base) + "-browser"


__all__ = [
    "BROWSER_OWNER_LABEL",
    "BROWSER_RUN_LABEL",
    "browser_binding",
    "browser_inspect_data",
    "container_id",
    "docker_inspect_data",
    "image_id",
]