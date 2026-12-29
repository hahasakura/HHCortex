"""Guarded HTTP transport for the MCP client.

The generic client permits
loopback/private MCP servers, but never connects to metadata, link-local or
other special-use ranges. DNS results are checked and dialed directly so a
rebinding cannot switch the destination afterwards.
"""

from __future__ import annotations

import importlib.util
import inspect
import ipaddress
import socket
import ssl
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOBackend, AnyIOStream
from httpcore._exceptions import ConnectError, ConnectTimeout, map_exceptions

from .errors import (
    AddressInvalidError,
    AddressNotAllowedError,
    AddressResolveError,
    ErrAddressNotAllowed,
)

DIAL_TIMEOUT = 15.0
IDLE_CONN_TIMEOUT = 90.0
TLS_HANDSHAKE_TIMEOUT = 10.0
EXPECT_CONTINUE_TIMEOUT = 1.0
MAX_IDLE_CONNS = 100
MAX_IDLE_CONNS_PER_HOST = 16
KEEPALIVE = 30.0

CGNAT_RANGE = ipaddress.ip_network("100.64.0.0/10")
BENCHMARK_RANGE = ipaddress.ip_network("198.18.0.0/15")
NAT64_RANGE = ipaddress.ip_network("64:ff9b::/96")
CURRENT_NET_RANGE = ipaddress.ip_network("0.0.0.0/8")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


@dataclass(frozen=True)
class IPAddr:
    """IP address holder; ``ip`` may be an address object or string."""

    ip: Any
    zone: str = ""


def _parse_ip(value: Any) -> IPAddress | None:
    if value is None:
        return None
    if isinstance(value, IPAddr):
        value = value.ip
    if isinstance(value, ipaddress.IPv4Address | ipaddress.IPv6Address):
        return value
    if isinstance(value, bytes | bytearray):
        try:
            value = bytes(value).decode("ascii")
        except UnicodeDecodeError:
            return None
    if not isinstance(value, str):
        return None
    try:
        return ipaddress.ip_address(value.strip())
    except ValueError:
        return None


def _canonical_ip(ip: IPAddress | None) -> str:
    if ip is None:
        return ""
    # IPv4-mapped IPv6 addresses are treated as IPv4.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def is_blocked_dial_ip(ip: Any) -> bool:
    """Report whether a dial target is metadata, link-local or special-use."""
    parsed = _parse_ip(ip)
    if parsed is None:
        return True
    if isinstance(parsed, ipaddress.IPv6Address) and parsed.ipv4_mapped is not None:
        parsed = parsed.ipv4_mapped
    if parsed.is_link_local or parsed.is_multicast or parsed.is_unspecified:
        return True
    if isinstance(parsed, ipaddress.IPv4Address):
        return parsed in CGNAT_RANGE or parsed in BENCHMARK_RANGE or parsed in CURRENT_NET_RANGE
    return parsed in NAT64_RANGE


def split_host_port(addr: str) -> tuple[str, str]:
    """Split host:port (including bracketed IPv6), mirroring net.SplitHostPort."""
    if not addr:
        raise ValueError("missing port in address")
    if addr.startswith("["):
        end = addr.find("]")
        if end < 0:
            raise ValueError("missing ']' in address")
        host = addr[1:end]
        rest = addr[end + 1 :]
        if not rest.startswith(":"):
            raise ValueError("missing port after host")
        return host, rest[1:]
    idx = addr.rfind(":")
    if idx < 0:
        raise ValueError("missing port in address")
    host = addr[:idx]
    port = addr[idx + 1 :]
    if ":" in host:
        raise ValueError("too many colons in address")
    return host, port


def join_host_port(host: str, port: str) -> str:
    """Join host and port, bracketing IPv6 literals like net.JoinHostPort."""
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}"


LookupResult = Sequence[Any] | None
LookupIP = Callable[[str], Awaitable[LookupResult] | LookupResult]
DialFunc = Callable[[str, str], Awaitable[Any] | Any]


async def _await_if_needed(result: Any) -> Any:
    if inspect.isawaitable(result):
        return await result
    return result


def guarded_dial_context(lookup_ip: LookupIP, dial: DialFunc) -> DialFunc:
    """Resolve a hostname once, reject disallowed addresses and dial the checked IP."""

    async def dial_context(network: str, addr: str) -> Any:
        try:
            host, port = split_host_port(addr)
        except ValueError as err:
            raise AddressInvalidError() from err
        host = host.strip("[]")
        ip = _parse_ip(host)
        if ip is not None:
            if is_blocked_dial_ip(ip):
                raise AddressNotAllowedError()
            target = join_host_port(_canonical_ip(ip), port)
            return await _await_if_needed(dial(network, target))
        try:
            candidates = await _await_if_needed(lookup_ip(host))
        except Exception as err:
            raise AddressResolveError(f"mcp address cannot be resolved: {err}") from err
        last_err: Exception | None = None
        for candidate in candidates or []:
            if hasattr(candidate, "ip"):
                raw_ip = candidate.ip
            elif hasattr(candidate, "IP"):
                raw_ip = candidate.IP
            else:
                raw_ip = candidate
            candidate_ip = _parse_ip(raw_ip)
            if is_blocked_dial_ip(candidate_ip):
                continue
            target = join_host_port(_canonical_ip(candidate_ip), port)
            try:
                return await _await_if_needed(dial(network, target))
            except Exception as err:
                last_err = err
                continue
        if last_err is not None:
            raise last_err
        raise AddressNotAllowedError()

    return dial_context


async def _default_lookup_ip(host: str) -> list[IPAddr]:
    infos = await anyio.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    out: list[IPAddr] = []
    seen: set[str] = set()
    for info in infos:
        sockaddr = info[4]
        address = sockaddr[0]
        if address in seen:
            continue
        seen.add(address)
        out.append(IPAddr(ip=address))
    return out


def new_guarded_dial_context(timeout: float = DIAL_TIMEOUT) -> DialFunc:
    """Resolver plus guarded TCP dialer."""

    async def dial(network: str, addr: str) -> Any:
        host, port = split_host_port(addr)
        host = host.strip("[]")
        with anyio.fail_after(timeout):
            return await anyio.connect_tcp(remote_host=host, remote_port=int(port or "0"))

    return guarded_dial_context(_default_lookup_ip, dial)


class _GuardedBackend(AnyIOBackend):
    """httpcore network backend that dials only checked IP literals."""

    def __init__(self, dial_timeout: float = DIAL_TIMEOUT) -> None:
        self._dial_timeout = dial_timeout

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> Any:
        options = list(socket_options or [])

        async def lookup_ip(name: str) -> list[IPAddr]:
            return await _default_lookup_ip(name)

        async def dial(network: str, address: str) -> Any:
            dial_host, dial_port = split_host_port(address)
            dial_host = dial_host.strip("[]")
            with anyio.fail_after(self._dial_timeout):
                stream = await anyio.connect_tcp(
                    remote_host=dial_host,
                    remote_port=int(dial_port or "0"),
                    local_host=local_address,
                )
            for option in options:
                stream._raw_socket.setsockopt(*option)
            return stream

        dial_context = guarded_dial_context(lookup_ip, dial)
        exc_map = {
            TimeoutError: ConnectTimeout,
            OSError: ConnectError,
            anyio.BrokenResourceError: ConnectError,
        }
        with map_exceptions(exc_map), anyio.fail_after(timeout):
            stream = await dial_context("tcp", join_host_port(host, str(port)))
        return AnyIOStream(stream)


def _http2_available() -> bool:
    return importlib.util.find_spec("h2") is not None


class GuardedTransport(httpx.AsyncHTTPTransport):
    """Direct-dial HTTP transport with no proxy and guarded address checks."""

    proxy = None

    def __init__(self, dial_timeout: float = DIAL_TIMEOUT) -> None:
        self.dial_timeout = dial_timeout
        self.proxy = None
        self.dial_context = new_guarded_dial_context(dial_timeout)
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl.create_default_context(),
            max_connections=MAX_IDLE_CONNS,
            max_keepalive_connections=MAX_IDLE_CONNS_PER_HOST,
            keepalive_expiry=IDLE_CONN_TIMEOUT,
            http1=True,
            http2=_http2_available(),
            network_backend=_GuardedBackend(dial_timeout),
        )


def new_guarded_transport(dial_timeout: float = DIAL_TIMEOUT) -> GuardedTransport:
    """Return the production guarded transport (equivalent to newGuardedTransport)."""
    return GuardedTransport(dial_timeout)


__all__ = [
    "BENCHMARK_RANGE",
    "CGNAT_RANGE",
    "CURRENT_NET_RANGE",
    "DIAL_TIMEOUT",
    "EXPECT_CONTINUE_TIMEOUT",
    "IDLE_CONN_TIMEOUT",
    "KEEPALIVE",
    "MAX_IDLE_CONNS",
    "MAX_IDLE_CONNS_PER_HOST",
    "NAT64_RANGE",
    "TLS_HANDSHAKE_TIMEOUT",
    "DialFunc",
    "ErrAddressNotAllowed",
    "GuardedTransport",
    "IPAddr",
    "LookupIP",
    "guarded_dial_context",
    "is_blocked_dial_ip",
    "join_host_port",
    "new_guarded_dial_context",
    "new_guarded_transport",
    "split_host_port",
]
