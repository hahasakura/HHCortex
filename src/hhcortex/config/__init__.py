"""Process-wide endpoint settings resolved once at startup."""

from __future__ import annotations

import os
import re
import threading
from dataclasses import dataclass, replace

DEFAULT_API_PORT = "8080"
DEFAULT_WORKER_ADDR = ":8081"


def _env(key: str) -> str:
    return os.environ.get(key, "").strip()


def _trim_url(u: str) -> str:
    return u.strip().rstrip("/")


def _env_url(key: str) -> str:
    return _trim_url(_env(key))


def _first_non_empty(*values: str) -> str:
    for v in values:
        v = v.strip()
        if v:
            return v
    return ""


@dataclass
class Endpoints:
    """Every address this process listens on or hands to others."""

    role: str = ""
    listen_addr: str = ""
    api_base: str = ""
    platform_base: str = ""
    platform_mcp_token: str = ""
    control_url: str = ""
    control_token: str = ""
    worker_fallback_url: str = ""
    agent_tool_gateway: str = ""
    collector_base: str = ""


def _http_port_from_env() -> str:
    port = _first_non_empty(_env("AGENTFLOW_HTTP_PORT"), DEFAULT_API_PORT)
    if not re.fullmatch(r"[+-]?\d+", port):
        raise ValueError(f'invalid AGENTFLOW_HTTP_PORT "{port}"')
    n = int(port)
    if n < 1 or n > 65535:
        raise ValueError(f'invalid AGENTFLOW_HTTP_PORT "{port}"')
    return port


def _split_host_port(addr: str) -> tuple[str, str] | None:
    """Split a host and port for the endpoint forms accepted by this package."""
    if not addr:
        return None
    if addr.startswith("["):
        end = addr.find("]")
        if end < 0:
            return None
        if end + 1 >= len(addr) or addr[end + 1] != ":":
            return None
        return addr[1:end], addr[end + 2 :]
    if addr.count(":") != 1:
        return None
    host, port = addr.split(":", 1)
    return host, port


def _join_host_port(host: str, port: str) -> str:
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def loopback_url(listen_addr: str) -> str:
    """Turn a listen address into a same-host http URL, mapping wildcard hosts to 127.0.0.1."""
    addr = listen_addr.strip()
    if not addr:
        return ""
    parsed = _split_host_port(addr)
    if parsed is None:
        if addr.startswith(":"):
            return "http://127.0.0.1" + addr
        return ""
    host, port = parsed
    if host in ("", "0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"
    return "http://" + _join_host_port(host, port)


def load_endpoints(role: str, addr_flag: str = "") -> Endpoints:
    """Resolve Endpoints for role from the -addr flag and env."""
    ep = Endpoints(
        role=role,
        platform_mcp_token=_env("AGENTFLOW_PLATFORM_MCP_TOKEN"),
        control_token=_env("AGENTFLOW_CONTROL_TOKEN"),
        worker_fallback_url=_env_url("AGENTFLOW_WORKER_URL"),
    )
    http_port = _http_port_from_env()
    configured_api = _env_url("AGENTFLOW_API_URL")
    if role == "worker":
        ep.listen_addr = _first_non_empty(addr_flag, DEFAULT_WORKER_ADDR)
        ep.control_url = _first_non_empty(
            _env_url("AGENTFLOW_CONTROL_URL"), loopback_url(ep.listen_addr)
        )
        ep.api_base = _first_non_empty(
            configured_api, "http://127.0.0.1:" + http_port
        )
        ep.platform_base = _first_non_empty(
            _env_url("AGENTFLOW_PLATFORM_MCP_URL"), configured_api
        )
    else:
        ep.listen_addr = _first_non_empty(addr_flag, ":" + http_port)
        ep.api_base = _first_non_empty(configured_api, loopback_url(ep.listen_addr))
        ep.platform_base = _first_non_empty(
            _env_url("AGENTFLOW_PLATFORM_MCP_URL"), ep.api_base
        )
    ep.agent_tool_gateway = _first_non_empty(
        _env_url("AGENTFLOW_AGENT_TOOL_GATEWAY_URL"), ep.api_base
    )
    ep.collector_base = _first_non_empty(ep.platform_base, ep.api_base)
    return ep


def with_private_agent_tool_gateway(ep: Endpoints, base: str) -> Endpoints:
    """Point native agent-tool callbacks at this process's own loopback listener."""
    if _env("AGENTFLOW_AGENT_TOOL_GATEWAY_URL") == "" and _trim_url(base) != "":
        return replace(ep, agent_tool_gateway=_trim_url(base))
    return ep


_current_lock = threading.RLock()
_current: Endpoints | None = None


def set_current(ep: Endpoints) -> None:
    """Publish the endpoints main resolved for package-level helpers."""
    global _current
    with _current_lock:
        _current = replace(ep)


def current() -> Endpoints:
    """Return the published endpoints, or the "all"-role defaults from the env."""
    with _current_lock:
        ep = _current
    if ep is not None:
        return replace(ep)
    try:
        return load_endpoints("all", "")
    except ValueError:
        base = "http://127.0.0.1:" + DEFAULT_API_PORT
        return Endpoints(
            role="all",
            listen_addr=":" + DEFAULT_API_PORT,
            api_base=base,
            platform_base=base,
            agent_tool_gateway=base,
            collector_base=base,
        )


def reset_current() -> None:
    """Test helper that resets the current endpoint configuration."""
    global _current
    with _current_lock:
        _current = None


# --- integration hosts -----------------------------------------------------

_integration_hostname = re.compile(r"^[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?$")


def integration_host(raw: str) -> str:
    value = raw.strip().lower()
    if not value:
        return ""
    if any(ch in value for ch in "/?#@\\"):
        return ""
    port_text = ""
    if ":" in value:
        if value.count(":") != 1:
            return ""
        host, port_text = value.split(":", 1)
        if not port_text or not port_text.isdigit():
            return ""
        n = int(port_text)
        if n < 1 or n > 65535:
            return ""
    else:
        host = value
    if not _integration_hostname.fullmatch(host) or ".." in host:
        return ""
    if port_text:
        return host + ":" + port_text
    return host


def gongfeng_host() -> str:
    """Return the explicitly configured managed Git host."""
    return integration_host(_env("AGENTFLOW_GONGFENG_HOST"))


def tapd_web_host() -> str:
    host = integration_host(_env("AGENTFLOW_TAPD_HOST"))
    if host:
        return host
    return "www.tapd.cn"