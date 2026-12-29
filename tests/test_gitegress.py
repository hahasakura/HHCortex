"""Git egress address policy tests."""

from __future__ import annotations

import asyncio
import contextlib
import datetime
import ipaddress
import ssl
import tempfile

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

from hhcortex.gitegress import (
    AllowCIDRsEnv,
    Client,
    ErrHTTPSAddressChanged,
    ErrNonPublicAddress,
    GitEgressError,
    check_address,
    public,
)

_HTTP_RESPONSES = {
    "/redirect": (
        b"HTTP/1.1 302 Found\r\n"
        b"Location: /target\r\n"
        b"Content-Length: 0\r\n"
        b"Connection: close\r\n\r\n"
    ),
}


async def _start_http_server(
    ssl_context: ssl.SSLContext | None = None,
    seen_paths: list[str] | None = None,
) -> tuple[asyncio.AbstractServer, int]:
    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            try:
                raw = await reader.readuntil(b"\r\n\r\n")
            except Exception:
                return
            first = raw.split(b"\r\n", 1)[0].split(b" ")
            path = first[1].decode("ascii") if len(first) >= 2 else "/"
            if seen_paths is not None:
                seen_paths.append(path)
            response = _HTTP_RESPONSES.get(
                path,
                b"HTTP/1.1 204 No Content\r\nConnection: close\r\n\r\n",
            )
            writer.write(response)
            await writer.drain()
        finally:
            writer.close()
            with contextlib.suppress(Exception):
                await writer.wait_closed()

    server = await asyncio.start_server(handler, "127.0.0.1", 0, ssl=ssl_context)
    port = server.sockets[0].getsockname()[1]
    return server, port


def _make_certificate() -> tuple[str, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = issuer = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    now = datetime.datetime.now(datetime.UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=7))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    directory = tempfile.mkdtemp(prefix="managedcli-gitegress-cert-")
    cert_path = directory + "/cert.pem"
    key_path = directory + "/key.pem"
    with open(cert_path, "wb") as handle:
        handle.write(certificate.public_bytes(serialization.Encoding.PEM))
    with open(key_path, "wb") as handle:
        handle.write(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            )
        )
    return cert_path, key_path


def _is_certificate_error(exc: BaseException) -> bool:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        message = str(current).lower()
        if "certificate verify failed" in message or "certificate_verify_failed" in message:
            return True
        if isinstance(current, BaseExceptionGroup):
            stack.extend(current.exceptions)
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)
    return False


async def test_client_refuses_non_public_addresses_unless_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen_paths: list[str] = []
    server, port = await _start_http_server(seen_paths=seen_paths)
    url = f"http://127.0.0.1:{port}"
    try:
        monkeypatch.setenv(AllowCIDRsEnv, "")
        client = Client(None)
        try:
            with pytest.raises(ErrNonPublicAddress):
                await client.get(url)
            monkeypatch.setenv(AllowCIDRsEnv, "10.0.0.0/8, 127.0.0.0/8")
            response = await client.get(url + "/redirect")
            assert response.status_code == 302
            await response.aclose()
            assert "/target" not in seen_paths
        finally:
            await client.aclose()
    finally:
        server.close()
        await server.wait_closed()


def test_public_address_classification() -> None:
    cases = {
        "140.82.112.3": True,
        "2606:4700::1111": True,
        "127.0.0.1": False,
        "10.1.2.3": False,
        "172.16.0.1": False,
        "192.168.1.1": False,
        "169.254.169.254": False,
        "100.64.0.1": False,
        "0.0.0.0": False,
        "::1": False,
        "fd00::1": False,
        "fe80::1": False,
        "224.0.0.1": False,
        "198.18.0.1": False,
    }
    for raw, want in cases.items():
        assert public(raw) is want, raw
    with pytest.raises(GitEgressError):
        check_address("[::ffff:127.0.0.1]:443", None, None)


async def test_https_client_enforces_current_host_authorization_before_tls(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(AllowCIDRsEnv, "")
    cert_path, key_path = _make_certificate()
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(certfile=cert_path, keyfile=key_path)
    server, port = await _start_http_server(ssl_context=server_context)
    target = f"127.0.0.1:{port}"
    url = f"https://{target}/"
    approved: list[ipaddress.IPv4Address | ipaddress.IPv6Address] | None = None

    def lookup(address: str):
        if address == target:
            return approved
        return None

    client = Client(lookup)
    try:
        with pytest.raises(ErrNonPublicAddress):
            await client.get(url)

        monkeypatch.setenv(AllowCIDRsEnv, "127.0.0.1/32")
        approved = [ipaddress.ip_address("10.1.2.3")]
        with pytest.raises(ErrHTTPSAddressChanged):
            await client.get(url)

        monkeypatch.setenv(AllowCIDRsEnv, "")
        approved = [ipaddress.ip_address("127.0.0.1")]
        with pytest.raises(Exception) as caught:
            await client.get(url)
        assert _is_certificate_error(caught.value), repr(caught.value)

        trusted = Client(lookup, ssl_context=ssl.create_default_context(cafile=cert_path))
        try:
            response = await trusted.get(url)
            assert response.status_code == 204
            await response.aclose()
        finally:
            await trusted.aclose()

        approved = None
        with pytest.raises(ErrNonPublicAddress):
            await client.get(url)
    finally:
        await client.aclose()
        server.close()
        await server.wait_closed()