"""Layer-2 tests for AES-GCM cipher adapter."""

from __future__ import annotations

import base64

import pytest

from app.adapters.crypto import AesGcmCipher
from app.domain.errors import SecretKeyError

SECRET = base64.urlsafe_b64encode(b"calendar-hub-local-dev-key-32b!!").decode()
OTHER_SECRET = base64.urlsafe_b64encode(b"different-secret-key-32-bytes!!!").decode()


def test_encrypt_decrypt_round_trip_and_unique_nonces() -> None:
    cipher = AesGcmCipher(SECRET)
    first = cipher.encrypt("Bearer secret-token")
    second = cipher.encrypt("Bearer secret-token")
    assert first != "Bearer secret-token"
    assert first != second
    assert cipher.decrypt(first) == "Bearer secret-token"
    assert cipher.decrypt(second) == "Bearer secret-token"


def test_wrong_key_and_tampered_or_truncated_ciphertext_raise() -> None:
    cipher = AesGcmCipher(SECRET)
    other = AesGcmCipher(OTHER_SECRET)
    stored = cipher.encrypt("plain")

    with pytest.raises(SecretKeyError):
        other.decrypt(stored)

    blob = bytearray(base64.b64decode(stored))
    blob[-1] ^= 0x01
    with pytest.raises(SecretKeyError):
        cipher.decrypt(base64.b64encode(blob).decode("ascii"))

    for bad in ("not-base64!", base64.b64encode(b"short").decode("ascii")):
        with pytest.raises(SecretKeyError):
            cipher.decrypt(bad)


def test_missing_or_invalid_key_raises() -> None:
    short_key = base64.urlsafe_b64encode(b"too-short").decode()
    for bad_key in ("", "   ", "%%%not-b64%%%", short_key):
        with pytest.raises(SecretKeyError):
            AesGcmCipher(bad_key)


def test_equal_is_constant_time_compare() -> None:
    cipher = AesGcmCipher(SECRET)
    assert cipher.equal("abc", "abc") is True
    assert cipher.equal("abc", "abd") is False
