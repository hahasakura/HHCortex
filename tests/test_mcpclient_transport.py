"""MCP client transport tests."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from hhcortex.mcpclient import (
    AddressNotAllowedError,
    IPAddr,
    guarded_dial_context,
    is_blocked_dial_ip,
    join_host_port,
    new_guarded_transport,
    split_host_port,
)


def fake_dial(dialed: list[str]) -> Callable[[str, str], Any]:
    async def dial(_network: str, address: str) -> None:
        dialed.append(address)

    return dial


def fake_lookup(host: str, answers: list[str] | None) -> Callable[[str], Any]:
    async def lookup(asked: str) -> list[IPAddr]:
        if asked != host:
            raise RuntimeError("unexpected lookup for " + asked)
        return [IPAddr(ip=answer) for answer in answers or []]

    return lookup


def _dialed_with_fake(dialed: list[str]) -> Callable[[str, str], Any]:
    async def dial(network: str, address: str) -> None:
        dialed.append(f"{network} {address}")

    return dial


async def test_guarded_dial_dials_resolved_ip():
    dialed: list[str] = []
    dial = guarded_dial_context(
        fake_lookup("docs.example.com", ["93.184.216.34"]),
        _dialed_with_fake(dialed),
    )
    await dial("tcp", "docs.example.com:8443")
    assert dialed == ["tcp 93.184.216.34:8443"]


async def test_guarded_dial_skips_blocked_answer():
    dialed: list[str] = []
    dial = guarded_dial_context(
        fake_lookup("mixed.example.com", ["169.254.169.254", "100.64.0.1", "93.184.216.34"]),
        _dialed_with_fake(dialed),
    )
    await dial("tcp", "mixed.example.com:80")
    assert dialed == ["tcp 93.184.216.34:80"]


async def test_guarded_dial_blocks_forbidden_addresses():
    blocked = [
        "169.254.169.254",
        "fe80::1",
        "ff02::1",
        "100.64.0.1",
        "100.100.100.200",
        "198.18.0.1",
        "64:ff9b::a00:1",
        "0.1.2.3",
        "0.0.0.0",
        "::",
    ]
    for ip in blocked:
        dialed: list[str] = []
        dial = guarded_dial_context(fake_lookup("unused.example.com", []), _dialed_with_fake(dialed))
        with pytest.raises(AddressNotAllowedError) as literal_err:
            await dial("tcp", join_host_port(ip, "443"))
        assert "not allowed" in str(literal_err.value)
        assert dialed == []

        dialed = []
        dial = guarded_dial_context(fake_lookup("rebind.example.com", [ip]), _dialed_with_fake(dialed))
        with pytest.raises(AddressNotAllowedError) as resolved_err:
            await dial("tcp", "rebind.example.com:443")
        assert "not allowed" in str(resolved_err.value)
        assert dialed == []


async def test_guarded_dial_allows_loopback_private_and_public_addresses():
    allowed = [
        "127.0.0.1",
        "::1",
        "10.1.2.3",
        "172.16.5.4",
        "192.168.1.1",
        "fd00::1",
        "8.8.8.8",
        "93.184.216.34",
        "2606:4700:4700::1111",
    ]
    for ip in allowed:
        dialed: list[str] = []
        dial = guarded_dial_context(fake_lookup("unused.example.com", []), _dialed_with_fake(dialed))
        await dial("tcp", join_host_port(ip, "443"))
        assert len(dialed) == 1


async def test_guarded_dial_rejects_unresolvable_and_malformed_addresses():
    dialed: list[str] = []

    async def down(_host: str) -> list[IPAddr]:
        raise RuntimeError("dns down")

    dial = guarded_dial_context(down, _dialed_with_fake(dialed))
    with pytest.raises(Exception) as resolve_err:
        await dial("tcp", "gone.example.com:443")
    assert "cannot be resolved" in str(resolve_err.value)
    with pytest.raises(Exception) as invalid_err:
        await dial("tcp", "missing-port")
    assert "invalid" in str(invalid_err.value)
    assert dialed == []


async def test_guarded_dial_falls_back_across_allowed_addresses_skipping_blocked():
    dialed: list[str] = []

    async def dial(_network: str, address: str) -> None:
        dialed.append(address)
        if address == "[fd00::1]:443":
            raise RuntimeError("network is unreachable")

    guarded = guarded_dial_context(
        fake_lookup("dual.example.com", ["fd00::1", "169.254.169.254", "93.184.216.34"]),
        dial,
    )
    await guarded("tcp", "dual.example.com:443")
    assert dialed == ["[fd00::1]:443", "93.184.216.34:443"]


async def test_guarded_dial_returns_dial_error_when_all_allowed_fail():
    dialed: list[str] = []

    async def refused(_network: str, address: str) -> None:
        dialed.append(address)
        raise RuntimeError("connection refused")

    guarded = guarded_dial_context(
        fake_lookup("down.example.com", ["169.254.169.254", "93.184.216.34"]),
        refused,
    )
    with pytest.raises(Exception) as excinfo:
        await guarded("tcp", "down.example.com:443")
    assert "connection refused" in str(excinfo.value)
    assert dialed == ["93.184.216.34:443"]


async def test_new_guarded_transport_has_no_proxy():
    transport = new_guarded_transport()
    assert getattr(transport, "proxy", None) is None
    assert callable(transport.dial_context)
    with pytest.raises(AddressNotAllowedError):
        await transport.dial_context("tcp", "169.254.169.254:80")


def test_guarded_dial_ip_predicate_and_host_port_helpers():
    for ip in ("169.254.169.254", "::ffff:169.254.169.254", "100.64.0.1", None):
        assert is_blocked_dial_ip(ip) is True
    for ip in ("127.0.0.1", "10.0.0.1", "8.8.8.8", "::1", "fd00::1", "::ffff:8.8.8.8"):
        assert is_blocked_dial_ip(ip) is False
    assert split_host_port("[::1]:443") == ("::1", "443")
    assert split_host_port("example.com:80") == ("example.com", "80")
    assert join_host_port("::1", "443") == "[::1]:443"
    assert join_host_port("example.com", "443") == "example.com:443"


async def test_guarded_transport_dials_local_server_end_to_end():
    async def on_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            request = await reader.readuntil(b"\r\n\r\n")
            assert b"GET / HTTP/1.1" in request
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
    sockets = server.sockets
    assert sockets
    port = sockets[0].getsockname()[1]
    try:
        transport = new_guarded_transport()
        async with httpx.AsyncClient(transport=transport, timeout=5.0) as http:
            resp = await http.get(f"http://127.0.0.1:{port}/")
            assert resp.status_code == 200
            assert resp.text == "ok"
    finally:
        server.close()
        await server.wait_closed()
