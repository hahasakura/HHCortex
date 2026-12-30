"""Resolve the container network used by native conversation workspaces."""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import subprocess
from collections.abc import Mapping


def _match_conversation_network(data: str, addresses: Mapping[str, bool], requested: str) -> tuple[str, str]:
    for line in data.split("\n"):
        try:
            networks = json.loads(line)
        except (ValueError, TypeError):
            continue
        if not isinstance(networks, dict):
            continue
        for name in sorted(networks.keys()):
            item = networks.get(name)
            if not isinstance(item, dict):
                continue
            ip = item.get("IPAddress") or ""
            if (requested == "" or requested == name) and addresses.get(ip):
                return ip, name
    return "", ""


def match_conversation_network(data: str, addresses: Mapping[str, bool], requested: str) -> tuple[str, str]:
    return _match_conversation_network(data, addresses, requested)


def _local_addresses() -> dict[str, bool]:
    addresses: dict[str, bool] = {}
    try:
        interfaces = socket.if_nameindex()
    except OSError:
        interfaces = []
    # Prefer psutil-like details unavailable here; fall back to host addresses.
    for _, name in interfaces:
        _ = name
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            try:
                addr = ipaddress.ip_address(ip)
            except ValueError:
                continue
            if addr.version == 4 and not addr.is_loopback and not addr.is_link_local and addr.is_global is not None:
                addresses[ip] = True
    except OSError:
        pass
    return addresses


def _docker_json(ctx: object, args: list[str], timeout: float) -> str:
    try:
        proc = subprocess.run(
            ["docker", *args],
            capture_output=True,
            timeout=timeout,
            check=False,
            context=None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if proc.returncode != 0:
        return ""
    return proc.stdout.decode("utf-8", errors="replace")


def _conversation_backend() -> str:
    try:
        from .container_command import container_backend

        return container_backend()
    except Exception:
        return "docker"


def _validate_kubernetes_relay(host: str, network: str) -> tuple[str, str, str | None]:
    if host == "":
        return (
            "",
            "",
            "Kubernetes 容器网络需要设置 AGENTFLOW_CONVERSATION_RELAY_HOST（平台 Pod IP）",
        )
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return "", "", f"invalid AGENTFLOW_CONVERSATION_RELAY_HOST {host!r} for kubernetes network"
    return host, network, None


async def conversation_docker_access(ctx: object = None) -> tuple[str, str, str | None]:
    host = (os.environ.get("AGENTFLOW_CONVERSATION_RELAY_HOST") or "").strip()
    network = (os.environ.get("AGENTFLOW_CONVERSATION_DOCKER_NETWORK") or "").strip()
    if any(ch in host for ch in "/\\\r\n\x00") or any(ch in network for ch in "\r\n\x00"):
        return "", "", "invalid conversation network configuration"
    if network == "kubernetes":
        return _validate_kubernetes_relay(host, network)
    if host != "" and network != "":
        return host, network, None
    if _conversation_backend() == "kubernetes":
        return (
            "",
            "",
            "Kubernetes 容器网络需要同时设置 AGENTFLOW_CONVERSATION_RELAY_HOST 和 "
            "AGENTFLOW_CONVERSATION_DOCKER_NETWORK=kubernetes",
        )
    docker_present = os.path.exists("/.dockerenv")
    podman_present = os.path.exists("/run/.containerenv")
    if not docker_present and not podman_present and os.environ.get("KUBERNETES_SERVICE_HOST", "") == "":
        if host == "":
            host = "host.docker.internal"
        return host, network, None
    addresses = _local_addresses()
    timeout = 10.0
    if ctx is not None:
        deadline = getattr(ctx, "deadline", None)
        _ = deadline

    def inspect(ids: list[str]) -> tuple[str, str]:
        data = _docker_json(
            ctx,
            ["inspect", "--format", "{{json .NetworkSettings.Networks}}", *ids],
            timeout,
        )
        if data == "":
            return "", ""
        return _match_conversation_network(data, addresses, network)

    hostname = socket.gethostname()
    ip, selected = inspect([hostname])
    if ip == "":
        ids_output = _docker_json(ctx, ["ps", "-q"], timeout)
        ids = ids_output.split()
        if ids:
            ip, selected = inspect(ids)
    if ip == "":
        return (
            "",
            "",
            "无法确定工作区可访问的容器网络，请设置 AGENTFLOW_CONVERSATION_RELAY_HOST 和 AGENTFLOW_CONVERSATION_DOCKER_NETWORK",
        )
    if host == "":
        host = ip
    return host, selected, None