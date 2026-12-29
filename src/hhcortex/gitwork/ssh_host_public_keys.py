"""OpenSSH host public key normalization for managed Git host trust."""

from __future__ import annotations

import base64
import hashlib
import struct

MAX_SSH_HOST_PUBLIC_KEY_BYTES = 16 << 10
MAX_SSH_HOST_PUBLIC_KEYS = 8
MaxSSHHostPublicKeyBytes = MAX_SSH_HOST_PUBLIC_KEY_BYTES

_KNOWN_KEY_TYPES = {
    "ssh-ed25519",
    "ssh-rsa",
    "ecdsa-sha2-nistp256",
    "ecdsa-sha2-nistp384",
    "ecdsa-sha2-nistp521",
    "ssh-dss",
    "sk-ssh-ed25519@openssh.com",
    "sk-ecdsa-sha2-nistp256@openssh.com",
}


class SSHHostPublicKeyError(ValueError):
    """Invalid SSH host public key input."""


def _parse_openssh_public_key(line: str) -> tuple[str, bytes] | None:
    fields = line.split()
    if len(fields) < 2:
        return None
    key_type, blob_text = fields[0], fields[1]
    if key_type not in _KNOWN_KEY_TYPES:
        return None
    try:
        blob = base64.b64decode(blob_text.encode("ascii"), validate=True)
    except Exception:
        return None
    if len(blob) < 4:
        return None
    length = struct.unpack(">I", blob[:4])[0]
    if length > len(blob) - 4:
        return None
    embedded = blob[4 : 4 + length]
    try:
        embedded_type = embedded.decode("ascii")
    except UnicodeDecodeError:
        return None
    if embedded_type != key_type:
        return None
    return key_type, blob


def _marshal_authorized_key(key_type: str, blob: bytes) -> str:
    return f"{key_type} {base64.b64encode(blob).decode('ascii')}\n"


def _fingerprint_sha256(blob: bytes) -> str:
    digest = hashlib.sha256(blob).digest()
    encoded = base64.b64encode(digest).decode("ascii").rstrip("=")
    return f"SHA256:{encoded}"


def normalize_ssh_host_public_keys(value: str) -> tuple[str, list[str]]:
    raw = value or ""
    if len(raw.encode("utf-8")) > MAX_SSH_HOST_PUBLIC_KEY_BYTES:
        raise SSHHostPublicKeyError("SSH 主机公钥不能超过 16 KiB")
    output: list[str] = []
    fingerprints: list[str] = []
    seen: set[str] = set()
    for line in raw.split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith(("@", "ssh-", "ecdsa-", "sk-")):
            # Options are not accepted for host keys, and user certificates
            # cannot be registered as server host keys.
            if not line.startswith("@") and "-cert-v01@openssh.com" in line.split()[0]:
                raise SSHHostPublicKeyError("请输入服务器主机公钥")
            if line.startswith("@"):
                raise SSHHostPublicKeyError("请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头")
        parsed = _parse_openssh_public_key(line)
        if parsed is None:
            raise SSHHostPublicKeyError("请输入 OpenSSH 格式的主机公钥，每行一把，例如以 ssh-ed25519 开头")
        key_type, blob = parsed
        if "-cert-v01@openssh.com" in key_type:
            raise SSHHostPublicKeyError("请输入服务器主机公钥")
        fingerprint = _fingerprint_sha256(blob)
        if fingerprint in seen:
            continue
        seen.add(fingerprint)
        output.append(_marshal_authorized_key(key_type, blob))
        fingerprints.append(fingerprint)
        if len(fingerprints) > MAX_SSH_HOST_PUBLIC_KEYS:
            raise SSHHostPublicKeyError(f"每个 SSH 主机最多可登记 {MAX_SSH_HOST_PUBLIC_KEYS} 把公钥")
    if not fingerprints:
        raise SSHHostPublicKeyError("请输入 SSH 主机公钥")
    return "".join(output).strip(), fingerprints


NormalizeSSHHostPublicKeys = normalize_ssh_host_public_keys