"""Tests for credential keyring encryption and decryption."""

from __future__ import annotations

import base64

import pytest

from hhcortex import credcrypt


def key(b: int) -> str:
    return base64.b64encode(bytes([b]) * 32).decode("ascii")


def test_parse_validates_format():
    empty = credcrypt.parse("  ")
    assert not empty and empty.current_kid() == ""
    for bad in [
        "nokey",
        "k1:" + base64.b64encode(b"short").decode("ascii"),
        "bad kid!:" + key(1),
        "k1:" + key(1) + ",k1:" + key(2),
        "k1:%%%",
    ]:
        with pytest.raises(ValueError):
            credcrypt.parse(bad)
    k = credcrypt.parse("new:" + key(2) + ", old:" + key(1))
    assert k.current_kid() == "new"


def test_seal_open_round_trip_and_binding():
    k = credcrypt.parse("k1:" + key(1))
    plaintext = b'{"secret":"s3cr3t"}'
    sealed = k.seal(plaintext, "bot-1|feishu")
    assert sealed.startswith("lf1:k1:")
    assert "s3cr3t" not in sealed
    again = k.seal(plaintext, "bot-1|feishu")
    assert again != sealed, "nonce reused"
    assert k.open(sealed, "bot-1|feishu") == plaintext
    with pytest.raises(credcrypt.ErrDecrypt):
        k.open(sealed, "bot-2|feishu")
    tampered = sealed[:-4] + "AAAA"
    with pytest.raises(credcrypt.ErrDecrypt):
        k.open(tampered, "bot-1|feishu")
    with pytest.raises(credcrypt.ErrDecrypt):
        k.open("lf1:k1:not-base64", "bot-1|feishu")
    with pytest.raises(credcrypt.ErrDecrypt):
        k.open("plain", "x")


def test_rotation_and_missing_keys():
    old = credcrypt.parse("k1:" + key(1))
    sealed = old.seal(b"v", "a")
    rotated = credcrypt.parse("k2:" + key(2) + ",k1:" + key(1))
    assert rotated.open(sealed, "a") == b"v"
    assert rotated.needs_rewrap(sealed)
    assert not rotated.needs_rewrap(rotated.seal(b"x", "a"))
    assert rotated.needs_rewrap("legacy")
    assert not rotated.needs_rewrap("")

    dropped = credcrypt.parse("k2:" + key(2))
    with pytest.raises(credcrypt.ErrKeyMissing):
        dropped.open(sealed, "a")

    # An empty keyring behaves as a missing keyring: no sealing, no opening, no kid.
    none = credcrypt.parse("  ")
    with pytest.raises(credcrypt.ErrKeyMissing):
        none.seal(b"v", "a")
    with pytest.raises(credcrypt.ErrKeyMissing):
        none.open(sealed, "a")
    with pytest.raises(credcrypt.ErrDecrypt):
        none.open("plain", "x")
    assert none.current_kid() == ""

    assert credcrypt.kid_of(sealed) == "k1"
    assert credcrypt.kid_of("plain") == ""
    assert credcrypt.is_sealed(sealed)