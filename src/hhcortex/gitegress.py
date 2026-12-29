"""Git egress policy.

Connections to user-configured Git
hosts are only made to public addresses unless an operator allows a network in
``AGENTFLOW_GIT_EGRESS_ALLOW_CIDRS`` or an administrator authorizes a specific
HTTPS host.  The address is checked after DNS resolution, immediately before
the TCP connection is made.  Redirects are returned to the caller, never
followed, and environment proxies are ignored.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import os
import socket
import ssl
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import anyio
import httpcore
import httpx
from httpcore._backends.anyio import AnyIOStream

AllowCIDRsEnv = "AGENTFLOW_GIT_EGRESS_ALLOW_CIDRS"

CONNECT_TIMEOUT = 10.0
TOTAL_TIMEOUT = 30.0
TLS_HANDSHAKE_TIMEOUT = 10.0
RESPONSE_HEADER_TIMEOUT = 20.0


class GitEgressError(Exception):
    """Base class for Git egress policy failures."""


class ErrNonPublicAddress(GitEgressError):
    """The dialed address is not public and is not in the allow list."""

    prefix = "git egress: address is not public"


class ErrHTTPSAddressChanged(GitEgressError):
    """The HTTPS host resolved to an address outside its authorization."""

    prefix = "git egress: HTTPS address is outside the host authorization"


class ErrHTTPSHostLookup(GitEgressError):
    """The HTTPS host authorization callback failed."""

    prefix = "git egress: could not load HTTPS host authorization"


NonPublicAddressError = ErrNonPublicAddress
HTTPSAddressChangedError = ErrHTTPSAddressChanged
HTTPSHostLookupError = ErrHTTPSHostLookup

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address
IPNetwork = ipaddress.IPv4Network | ipaddress.IPv6Network
HTTPSHostLookup = Callable[[str], "Iterable[IPAddress | str] | None | Awaitable[Iterable[IPAddress | str] | None]"]

_NON_PUBLIC: tuple[IPNetwork, ...] = tuple(
    ipaddress.ip_network(value)
    for value in (
        "0.0.0.0/8",
        "100.64.0.0/10",
        "192.0.0.0/24",
        "198.18.0.0/15",
        "64:ff9b::/96",
        "2001:db8::/32",
    )
)

_PRIVATE_V4: tuple[IPNetwork, ...] = (
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
)
_PRIVATE_V6: tuple[IPNetwork, ...] = (ipaddress.ip_network("fc00::/7"),)
_LINK_LOCAL_V4: tuple[IPNetwork, ...] = (ipaddress.ip_network("169.254.0.0/16"),)
_LINK_LOCAL_V6: tuple[IPNetwork, ...] = (ipaddress.ip_network("fe80::/10"),)


def _parse_ip(raw: IPAddress | str) -> IPAddress:
    if isinstance(raw, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return raw
    return ipaddress.ip_address(str(raw))


def _unmap(ip: IPAddress) -> IPAddress:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    return ip


def _in_any(ip: IPAddress, networks: Iterable[IPNetwork]) -> bool:
    return any(ip.version == net.version and ip in net for net in networks)


def _is_private(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return _in_any(ip, _PRIVATE_V4)
    return _in_any(ip, _PRIVATE_V6)


def _is_link_local_unicast(ip: IPAddress) -> bool:
    if isinstance(ip, ipaddress.IPv4Address):
        return _in_any(ip, _LINK_LOCAL_V4)
    return _in_any(ip, _LINK_LOCAL_V6)


_BROADCAST_V4 = ipaddress.IPv4Address("255.255.255.255")


def public(ip: IPAddress | str) -> bool:
    """Classify public addresses like a standard IP address parser."""

    addr = _unmap(_parse_ip(ip))
    if addr.is_unspecified or addr.is_loopback or addr.is_multicast or _is_link_local_unicast(addr):
        return False
    if isinstance(addr, ipaddress.IPv4Address) and addr == _BROADCAST_V4:
        return False
    if _is_private(addr):
        return False
    return not _in_any(addr, _NON_PUBLIC)


def allowed_prefixes() -> list[IPNetwork]:
    out: list[IPNetwork] = []
    for raw in os.environ.get(AllowCIDRsEnv, "").split(","):
        text = raw.strip()
        if not text:
            continue
        try:
            prefix = ipaddress.ip_network(text, strict=False)
        except ValueError:
            continue
        out.append(prefix)
    return out


def _parse_address_port(address: str) -> tuple[IPAddress, int]:
    text = str(address)
    host: str
    port_text: str
    if text.startswith("["):
        end = text.find("]:")
        if end < 0:
            raise ValueError(address)
        host = text[1:end]
        port_text = text[end + 2 :]
    else:
        if text.count(":") != 1:
            raise ValueError(address)
        host, port_text = text.rsplit(":", 1)
    if not port_text.isdigit():
        raise ValueError(address)
    port = int(port_text)
    if port < 0 or port > 65535:
        raise ValueError(address)
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError as exc:
        raise ValueError(address) from exc
    return ip, port


def _go_quote(value: str) -> str:
    return json.dumps(value, ensure_ascii=False)


def _check_ip(ip: IPAddress, allowed: Iterable[IPNetwork], approved: Iterable[IPAddress] | None) -> None:
    addr = _unmap(ip)
    if approved is not None:
        for candidate in approved:
            if _parse_ip(candidate) == addr:
                return
        raise ErrHTTPSAddressChanged(str(ErrHTTPSAddressChanged.prefix))
    for prefix in allowed:
        if addr.version == prefix.version and addr in prefix:
            return
    if not public(addr):
        raise ErrNonPublicAddress(f"{ErrNonPublicAddress.prefix}: {addr}; allow it in {AllowCIDRsEnv}")


def check_address(
    address: str,
    allowed: Iterable[IPNetwork] | None,
    approved: Iterable[IPAddress] | None,
) -> None:
    try:
        ip, _port = _parse_address_port(address)
    except ValueError as exc:
        raise GitEgressError(f"git egress: unexpected address {_go_quote(str(address))}") from exc
    _check_ip(ip, allowed or (), approved)


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _format_host_port(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return f"[{host}]:{port}"
    return f"{host}:{port}"


async def _resolve(host: str, port: int) -> list[IPAddress]:
    try:
        direct = ipaddress.ip_address(host.split("%", 1)[0])
        return [direct]
    except ValueError:
        pass
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    out: list[IPAddress] = []
    seen: set[str] = set()
    for family, _socktype, _proto, _canonname, sockaddr in infos:
        if family == socket.AF_INET6:
            raw = sockaddr[0]
        else:
            raw = sockaddr[0]
        try:
            ip = ipaddress.ip_address(str(raw).split("%", 1)[0])
        except ValueError:
            continue
        key = str(ip)
        if key not in seen:
            seen.add(key)
            out.append(ip)
    return out


async def _connect_to_address(
    ip: IPAddress,
    port: int,
    *,
    timeout: float | None,
    local_address: str | None,
    socket_options: Iterable[Any] | None,
) -> AnyIOStream:
    try:
        with anyio.fail_after(timeout):
            stream = await anyio.connect_tcp(
                remote_host=str(ip),
                remote_port=port,
                local_host=local_address,
            )
            options = list(socket_options or ())
            if options:
                raw_socket = await stream.extra(anyio.abc.SocketAttribute.raw_socket)
                for option in options:
                    raw_socket.setsockopt(*option)
            return AnyIOStream(stream)
    except TimeoutError as exc:
        raise httpcore.ConnectTimeout(str(exc)) from exc
    except OSError as exc:
        raise httpcore.ConnectError(str(exc)) from exc


async def _dial_with_policy(
    host: str,
    port: int,
    *,
    lookup: HTTPSHostLookup | None,
    approved: Iterable[IPAddress] | None,
    timeout: float | None,
    local_address: str | None,
    socket_options: Iterable[Any] | None,
) -> AnyIOStream:
    allowed = allowed_prefixes()
    approved_list: list[IPAddress] | None
    if approved is not None:
        approved_list = [_parse_ip(item) for item in approved]
    elif lookup is not None:
        address = _format_host_port(host, port)
        try:
            with anyio.fail_after(CONNECT_TIMEOUT):
                raw = await _maybe_await(lookup(address))
        except TimeoutError as exc:
            raise ErrHTTPSHostLookup(f"{ErrHTTPSHostLookup.prefix}: {exc}") from exc
        except Exception as exc:
            raise ErrHTTPSHostLookup(f"{ErrHTTPSHostLookup.prefix}: {exc}") from exc
        if raw is None:
            approved_list = None
        else:
            approved_list = [_parse_ip(item) for item in raw]
    else:
        approved_list = None

    addrs = await _resolve(host, port)
    first_error: Exception | None = None
    for ip in addrs:
        try:
            _check_ip(ip, allowed, approved_list)
        except GitEgressError as exc:
            if first_error is None:
                first_error = exc
            continue
        try:
            return await _connect_to_address(
                ip,
                port,
                timeout=timeout,
                local_address=local_address,
                socket_options=socket_options,
            )
        except (httpcore.ConnectError, httpcore.ConnectTimeout) as exc:
            if first_error is None:
                first_error = exc
    if first_error is not None:
        raise first_error
    raise httpcore.ConnectError(f"no addresses found for {host}")


class _ValidatingBackend(httpcore.AsyncNetworkBackend):
    def __init__(self, lookup: HTTPSHostLookup | None) -> None:
        self._lookup = lookup

    async def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> AnyIOStream:
        return await _dial_with_policy(
            host,
            port,
            lookup=self._lookup,
            approved=None,
            timeout=timeout if timeout is not None else CONNECT_TIMEOUT,
            local_address=local_address,
            socket_options=socket_options,
        )

    async def connect_unix_socket(
        self,
        path: str,
        timeout: float | None = None,
        socket_options: Iterable[Any] | None = None,
    ) -> AnyIOStream:
        raise httpcore.UnsupportedProtocol("unix sockets are not supported for Git egress")

    async def sleep(self, seconds: float) -> None:
        await anyio.sleep(seconds)


class _EgressTransport(httpx.AsyncBaseTransport):
    def __init__(self, *, ssl_context: ssl.SSLContext, backend: _ValidatingBackend) -> None:
        self._pool = httpcore.AsyncConnectionPool(
            ssl_context=ssl_context,
            max_connections=100,
            max_keepalive_connections=0,
            keepalive_expiry=0.0,
            http1=True,
            http2=False,
            retries=0,
            network_backend=backend,
        )

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        from httpx._transports.default import AsyncResponseStream, map_httpcore_exceptions

        assert isinstance(request.stream, httpx.AsyncByteStream)
        req = httpcore.Request(
            method=request.method,
            url=httpcore.URL(
                scheme=request.url.raw_scheme,
                host=request.url.raw_host,
                port=request.url.port,
                target=request.url.raw_path,
            ),
            headers=request.headers.raw,
            content=request.stream,
            extensions=request.extensions,
        )
        with map_httpcore_exceptions():
            resp = await self._pool.handle_async_request(req)
        return httpx.Response(
            status_code=resp.status,
            headers=resp.headers,
            stream=AsyncResponseStream(resp.stream),
            extensions=resp.extensions,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()


def Client(
    lookup: HTTPSHostLookup | None = None,
    *,
    ssl_context: ssl.SSLContext | None = None,
    verify: bool | ssl.SSLContext | str = True,
) -> httpx.AsyncClient:
    """Return an HTTP client enforcing the Git egress policy on each dial."""

    if ssl_context is None:
        if isinstance(verify, ssl.SSLContext):
            ssl_context = verify
        else:
            ssl_context = httpx.create_ssl_context(verify=verify, cert=None, trust_env=False)
    transport = _EgressTransport(ssl_context=ssl_context, backend=_ValidatingBackend(lookup))
    timeout = httpx.Timeout(
        TOTAL_TIMEOUT,
        connect=CONNECT_TIMEOUT,
        read=RESPONSE_HEADER_TIMEOUT,
        write=CONNECT_TIMEOUT,
        pool=CONNECT_TIMEOUT,
    )
    return httpx.AsyncClient(
        transport=transport,
        timeout=timeout,
        follow_redirects=False,
        trust_env=False,
        http2=False,
    )


async def dial_context(
    network: str,
    address: str,
    *,
    timeout: float = CONNECT_TIMEOUT,
) -> AnyIOStream:
    """Apply the Git egress policy to the address selected by DNS."""

    del network
    try:
        ip, port = _parse_address_port(address)
    except ValueError as exc:
        raise GitEgressError(f"git egress: unexpected address {_go_quote(str(address))}") from exc
    return await _dial_with_policy(
        str(ip),
        port,
        lookup=None,
        approved=None,
        timeout=timeout,
        local_address=None,
        socket_options=None,
    )


DialContext = dial_context

__all__ = [
    "CONNECT_TIMEOUT",
    "TOTAL_TIMEOUT",
    "AllowCIDRsEnv",
    "Client",
    "DialContext",
    "ErrHTTPSAddressChanged",
    "ErrHTTPSHostLookup",
    "ErrNonPublicAddress",
    "GitEgressError",
    "HTTPSAddressChangedError",
    "HTTPSHostLookup",
    "HTTPSHostLookupError",
    "NonPublicAddressError",
    "allowed_prefixes",
    "check_address",
    "dial_context",
    "public",
]