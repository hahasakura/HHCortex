"""Minimal SSH agent protocol server and sandbox-side relay."""

from __future__ import annotations

import base64
import os
import queue
import shutil
import socket
import struct
import threading
from typing import Any

from .util import GitError

SSH_AGENT_RELAY_READY = "\n"
SSHAgentRelayReady = SSH_AGENT_RELAY_READY

SSH_AGENT_FAILURE = 5
SSH_AGENT_SUCCESS = 6
SSH_AGENT_C_EXTENSION_FAILURE = 28
SSH_AGENT_REQUEST_IDENTITIES = 11
SSH_AGENT_IDENTITIES_ANSWER = 12
SSH_AGENT_SIGN_REQUEST = 13
SSH_AGENT_SIGN_RESPONSE = 14
SSH_AGENT_EXTENSION_FAILURE = 28


def _ssh_string(data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + data


def _ssh_mpint(value: int) -> bytes:
    if value == 0:
        return _ssh_string(b"")
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _ssh_string(raw)


def _read_exact(stream: Any, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        if hasattr(stream, "recv"):
            chunk = stream.recv(size - len(data))
        else:
            chunk = stream.read(size - len(data))
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        if not chunk:
            raise EOFError
        data.extend(chunk)
    return bytes(data)


def _read_frame(stream: Any) -> bytes | None:
    try:
        header = _read_exact(stream, 4)
    except (EOFError, OSError):
        return None
    length = struct.unpack(">I", header)[0]
    if length > 16 << 20:
        raise ValueError("SSH agent message too large")
    try:
        return _read_exact(stream, length)
    except (EOFError, OSError):
        return None


def _send_frame(stream: Any, payload: bytes) -> None:
    frame = struct.pack(">I", len(payload)) + payload
    if hasattr(stream, "sendall"):
        stream.sendall(frame)
    else:
        stream.write(frame)
        flush = getattr(stream, "flush", None)
        if callable(flush):
            flush()


def _read_string(data: bytes, offset: int) -> tuple[bytes, int]:
    if offset + 4 > len(data):
        raise ValueError("short SSH string")
    length = struct.unpack(">I", data[offset : offset + 4])[0]
    start = offset + 4
    end = start + length
    if end > len(data):
        raise ValueError("short SSH string")
    return data[start:end], end


def _parse_identities(data: bytes, offset: int) -> list[tuple[bytes, bytes, bytes]]:
    count = struct.unpack(">I", data[offset : offset + 4])[0]
    offset += 4
    items: list[tuple[bytes, bytes, bytes]] = []
    for _ in range(count):
        blob, offset = _read_string(data, offset)
        comment, offset = _read_string(data, offset)
        _sig, offset = _read_string(data, offset)
        items.append((blob, _read_string(blob, 0)[0], comment))
    return items


def _sign_with_identity(identity: Any, data: bytes) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, ed25519, padding, rsa
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    key = identity.key
    if isinstance(key, ed25519.Ed25519PrivateKey):
        signature = key.sign(data)
        return _ssh_string(b"ssh-ed25519") + _ssh_string(signature)
    if isinstance(key, rsa.RSAPrivateKey):
        signature = key.sign(data, padding.PKCS1v15(), hashes.SHA256())
        return _ssh_string(b"rsa-sha2-256") + _ssh_string(signature)
    if isinstance(key, ec.EllipticCurvePrivateKey):
        name = identity.key_type
        if isinstance(key.curve, ec.SECP384R1):
            digest: Any = hashes.SHA384()
        elif isinstance(key.curve, ec.SECP521R1):
            digest = hashes.SHA512()
        else:
            digest = hashes.SHA256()
        der = key.sign(data, ec.ECDSA(digest))
        r, s = decode_dss_signature(der)
        inner = _ssh_mpint(r) + _ssh_mpint(s)
        return _ssh_string(name.encode()) + _ssh_string(inner)
    raise ValueError("unsupported SSH key type")


def _handle_agent_message(keyring: list[Any], message: bytes) -> bytes:
    if not message:
        return bytes([SSH_AGENT_FAILURE])
    message_type = message[0]
    if message_type == SSH_AGENT_REQUEST_IDENTITIES:
        payload = bytearray([SSH_AGENT_IDENTITIES_ANSWER])
        payload.extend(struct.pack(">I", len(keyring)))
        for identity in keyring:
            payload.extend(_ssh_string(identity.public_blob))
            payload.extend(_ssh_string(b""))
        return bytes(payload)
    if message_type == SSH_AGENT_SIGN_REQUEST:
        try:
            key_blob, offset = _read_string(message, 1)
            data, offset = _read_string(message, offset)
            _flags = struct.unpack(">I", message[offset : offset + 4])[0] if offset + 4 <= len(message) else 0
        except (ValueError, struct.error):
            return bytes([SSH_AGENT_FAILURE])
        for identity in keyring:
            if identity.public_blob == key_blob:
                try:
                    signature = _sign_with_identity(identity, data)
                except Exception:
                    return bytes([SSH_AGENT_FAILURE])
                return bytes([SSH_AGENT_SIGN_RESPONSE]) + _ssh_string(signature)
        return bytes([SSH_AGENT_FAILURE])
    if 1 <= message_type <= 26:
        return bytes([SSH_AGENT_EXTENSION_FAILURE])
    return bytes([SSH_AGENT_FAILURE])


def serve_agent_stream(keyring: list[Any], stream: Any) -> None:
    """Serve SSH agent requests from a single connection."""
    while True:
        message = _read_frame(stream)
        if message is None:
            return
        response = _handle_agent_message(keyring, message)
        try:
            _send_frame(stream, response)
        except OSError:
            return


ServeAgentStream = serve_agent_stream


def run_ssh_agent_relay(directory: str, in_stream: Any, out_stream: Any) -> None:
    directory = os.path.normpath(directory)
    if os.path.dirname(directory) != "/tmp":
        raise GitError("Git SSH agent relay directory must be directly under /tmp")
    os.mkdir(directory, 0o700)
    try:
        socket_path = os.path.join(directory, "agent")
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(socket_path)
            listener.listen()
        except OSError:
            listener.close()
            raise
        responses: queue.Queue[bytes | None] = queue.Queue()
        stop_event = threading.Event()
        connections: set[Any] = set()
        connections_lock = threading.Lock()
        out_write_lock = threading.Lock()
        request_lock = threading.Lock()

        def stop_transport() -> None:
            stop_event.set()
            responses.put(None)
            try:
                listener.close()
            except OSError:
                pass
            with connections_lock:
                clients = list(connections)
            for conn in clients:
                try:
                    conn.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                try:
                    conn.close()
                except OSError:
                    pass

        def reader_loop() -> None:
            try:
                while not stop_event.is_set():
                    message = _read_frame(in_stream)
                    if message is None:
                        return
                    responses.put(message)
            except Exception:
                return
            finally:
                stop_transport()

        reader = threading.Thread(target=reader_loop, daemon=True)
        reader.start()

        def send_ready() -> None:
            if hasattr(out_stream, "sendall"):
                out_stream.sendall(b"\n")
            else:
                out_stream.write(b"\n")
                flush = getattr(out_stream, "flush", None)
                if callable(flush):
                    flush()

        send_ready()
        listener.settimeout(0.2)
        try:
            while not stop_event.is_set():
                try:
                    conn, _addr = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    break
                with connections_lock:
                    if stop_event.is_set():
                        conn.close()
                        break
                    connections.add(conn)
                thread = threading.Thread(
                    target=_relay_client,
                    args=(
                        conn,
                        out_stream,
                        out_write_lock,
                        responses,
                        stop_event,
                        request_lock,
                        connections,
                        connections_lock,
                    ),
                    daemon=True,
                )
                thread.start()
        finally:
            stop_transport()
            try:
                if hasattr(in_stream, "close"):
                    in_stream.close()
            except OSError:
                pass
    finally:
        shutil.rmtree(directory, ignore_errors=True)


RunSSHAgentRelay = run_ssh_agent_relay


def _relay_client(
    conn: Any,
    out_stream: Any,
    out_lock: threading.Lock,
    responses: queue.Queue[bytes | None],
    stop_event: threading.Event,
    request_lock: threading.Lock,
    connections: set[Any],
    connections_lock: threading.Lock,
) -> None:
    try:
        while not stop_event.is_set():
            message = _read_frame(conn)
            if message is None:
                return
            frame = struct.pack(">I", len(message)) + message
            with request_lock:
                if stop_event.is_set():
                    return
                with out_lock:
                    _write_stream(out_stream, frame)
                response = responses.get()
                if response is None:
                    stop_event.set()
                    return
                _send_frame(conn, response)
    except Exception:
        return
    finally:
        with connections_lock:
            connections.discard(conn)
        try:
            conn.close()
        except OSError:
            pass


def _write_stream(stream: Any, data: bytes) -> None:
    if hasattr(stream, "sendall"):
        stream.sendall(data)
    else:
        stream.write(data)
        flush = getattr(stream, "flush", None)
        if callable(flush):
            flush()


_ = (base64, _parse_identities)