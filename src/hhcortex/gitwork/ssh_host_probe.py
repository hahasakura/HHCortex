"""Probe one SSH endpoint for its raw host public key."""

from __future__ import annotations

import asyncio
import base64
import inspect
import socket
from typing import Any

from .ssh_remote import SSHHostScope, ssh_host_scope

SSH_HOST_KEY_PROBE_TIMEOUT = 5.0
ERR_SSH_HOST_KEY_OBSERVED = "SSH host key observed"


class _Observed(Exception):
    pass


def _authorized_key_from_paramiko(key: Any) -> str:
    return f"{key.get_name()} {base64.b64encode(key.asbytes()).decode('ascii')}"


def _probe_socket(sock: Any, endpoint: str) -> str:
    import paramiko

    host, _, port_text = endpoint.rpartition(":")
    host = host.strip("[]")
    port = int(port_text) if port_text.isdigit() else 22
    transport = paramiko.Transport(sock)
    try:
        options = transport.get_security_options()
        preferred = [
            "ssh-ed25519",
            "ecdsa-sha2-nistp256",
            "ecdsa-sha2-nistp384",
            "ecdsa-sha2-nistp521",
            "rsa-sha2-512",
            "rsa-sha2-256",
        ]
        options.key_types = [item for item in preferred if item in options.key_types]
        transport.start_client(timeout=SSH_HOST_KEY_PROBE_TIMEOUT)
        key = transport.get_remote_server_key()
        return _authorized_key_from_paramiko(key).strip()
    finally:
        try:
            transport.close()
        except Exception:
            pass
        _ = (host, port)


async def probe_ssh_host_public_key(ctx: Any, address: str, dial: Any = None) -> str:
    endpoint = ssh_host_scope(address)
    try:
        async with asyncio.timeout(SSH_HOST_KEY_PROBE_TIMEOUT):
            if dial is None:
                host, _, port_text = endpoint.rpartition(":")
                host = host.strip("[]")
                port = int(port_text) if port_text.isdigit() else 22
                sock = socket.create_connection((host, port), timeout=SSH_HOST_KEY_PROBE_TIMEOUT)
            else:
                sock = dial(ctx, "tcp", endpoint)
                if inspect.isawaitable(sock):
                    sock = await sock
            try:
                if sock is None:
                    raise OSError("dial returned no connection")
                return _probe_socket(sock, endpoint)
            except _Observed:
                raise
            finally:
                close = getattr(sock, "close", None)
                if callable(close):
                    try:
                        close()
                    except OSError:
                        pass
    except TimeoutError as exc:
        raise ValueError(f"无法读取 SSH 主机 {endpoint} 的公钥: {exc}") from None
    except Exception as exc:
        message = str(exc)
        if "connect" in message.lower() or isinstance(exc, OSError) and "timed out" in message.lower():
            raise ValueError(f"无法连接 SSH 主机 {endpoint}: {exc}") from None
        raise ValueError(f"无法读取 SSH 主机 {endpoint} 的公钥: {exc}") from None


ProbeSSHHostPublicKey = probe_ssh_host_public_key

_ = (SSHHostScope,)
