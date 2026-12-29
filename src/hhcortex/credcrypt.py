"""AES-256-GCM sealing for Bot credentials and authorization-bearing routes.

Keys come from AGENTFLOW_CREDENTIAL_KEYS:

    kid:base64(32 bytes)[,kid:base64(32 bytes)...]

The first key encrypts new values; every listed key can decrypt. Sealed
values are "lf1:<kid>:<base64(nonce||ciphertext)>". Additional data binds a
value to its owner so a ciphertext copied to another row fails to open.
"""

from __future__ import annotations

import base64
import binascii
import os
import re

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

ENV_KEYS = "AGENTFLOW_CREDENTIAL_KEYS"
_PREFIX = "lf1:"
_KID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_NONCE_SIZE = 12
_TAG_SIZE = 16


class CredCryptError(Exception):
    """Base class for credential sealing failures."""


class CredentialKeyMissing(CredCryptError):
    def __init__(self, message: str = "credential_key_missing") -> None:
        super().__init__(message)


class CredentialDecryptFailed(CredCryptError):
    def __init__(self, message: str = "credential_decrypt_failed") -> None:
        super().__init__(message)


ErrKeyMissing = CredentialKeyMissing
ErrDecrypt = CredentialDecryptFailed


class Keyring:
    """Holds the active write key and all decryption keys."""

    def __init__(self, current: str, keys: dict[str, AESGCM]) -> None:
        self._current = current
        self._keys = dict(keys)

    def __bool__(self) -> bool:
        # An empty keyring behaves like a missing keyring: it can read legacy
        # plaintext but cannot seal, and every sealed value needs a missing key.
        return bool(self._keys)

    def current_kid(self) -> str:
        return self._current

    def seal(self, plaintext: bytes, aad: str) -> str:
        if not self._current:
            raise CredentialKeyMissing()
        aead = self._keys[self._current]
        nonce = os.urandom(_NONCE_SIZE)
        sealed = nonce + aead.encrypt(nonce, plaintext, aad.encode("utf-8"))
        return _PREFIX + self._current + ":" + base64.b64encode(sealed).decode("ascii")

    def open(self, value: str, aad: str) -> bytes:
        if not is_sealed(value):
            raise CredentialDecryptFailed()
        kid, sep, encoded = value[len(_PREFIX) :].partition(":")
        if not sep:
            raise CredentialDecryptFailed()
        aead = self._keys.get(kid)
        if aead is None:
            raise CredentialKeyMissing()
        try:
            raw = base64.b64decode(encoded, validate=True)
        except (binascii.Error, ValueError):
            raise CredentialDecryptFailed() from None
        if len(raw) < _NONCE_SIZE + _TAG_SIZE:
            raise CredentialDecryptFailed()
        nonce, ciphertext = raw[:_NONCE_SIZE], raw[_NONCE_SIZE:]
        try:
            return aead.decrypt(nonce, ciphertext, aad.encode("utf-8"))
        except InvalidTag:
            raise CredentialDecryptFailed() from None

    def needs_rewrap(self, value: str) -> bool:
        if not is_sealed(value):
            return value != ""
        return kid_of(value) != self.current_kid()


def parse(raw: str) -> Keyring:
    """Build a keyring from the environment format. Empty input returns an empty keyring."""
    raw = raw.strip()
    if not raw:
        return Keyring("", {})
    keys: dict[str, AESGCM] = {}
    current = ""
    for i, part in enumerate(raw.split(",")):
        kid, sep, encoded = part.strip().partition(":")
        if not sep or not _KID_PATTERN.fullmatch(kid):
            raise ValueError(
                f"{ENV_KEYS}: entry {i + 1} must be kid:base64key with kid [A-Za-z0-9_-]{{1,32}}"
            )
        if kid in keys:
            raise ValueError(f'{ENV_KEYS}: duplicate kid "{kid}"')
        try:
            key = base64.b64decode(encoded.strip(), validate=True)
        except (binascii.Error, ValueError):
            key = b""
        if len(key) != 32:
            raise ValueError(f'{ENV_KEYS}: key "{kid}" must be base64 of exactly 32 bytes')
        keys[kid] = AESGCM(key)
        if i == 0:
            current = kid
    return Keyring(current, keys)


def from_env() -> Keyring:
    """Parse AGENTFLOW_CREDENTIAL_KEYS."""
    return parse(os.environ.get(ENV_KEYS, ""))


def is_sealed(value: str) -> bool:
    return value.startswith(_PREFIX)


def kid_of(value: str) -> str:
    if not is_sealed(value):
        return ""
    kid, _, _ = value[len(_PREFIX) :].partition(":")
    return kid


def needs_rewrap(k: Keyring, value: str) -> bool:
    if not is_sealed(value):
        return value != ""
    return kid_of(value) != k.current_kid()