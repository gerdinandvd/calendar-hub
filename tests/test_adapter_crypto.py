"""Layer-2 tests for AES-GCM cipher adapter."""

from __future__ import annotations

import base64

import pytest

from app.adapters.crypto import AesGcmCipher
from app.domain.errors import SecretKeyError

SECRET = base64.urlsafe_b64encode(b"calendar-hub-local-dev-key-32b!!").decode()


def test_encrypt_decrypt_round_trip() -> None:
    cipher = AesGcmCipher(SECRET)
    stored = cipher.encrypt("Bearer secret-token")
    assert stored != "Bearer secret-token"
    assert cipher.decrypt(stored) == "Bearer secret-token"


def test_tampered_ciphertext_raises() -> None:
    cipher = AesGcmCipher(SECRET)
    stored = cipher.encrypt("plain")
    blob = bytearray(base64.b64decode(stored))
    blob[-1] ^= 0x01
    with pytest.raises(SecretKeyError):
        cipher.decrypt(base64.b64encode(blob).decode("ascii"))


def test_missing_key_raises() -> None:
    with pytest.raises(SecretKeyError):
        AesGcmCipher("")


def test_equal_is_constant_time_compare() -> None:
    cipher = AesGcmCipher(SECRET)
    assert cipher.equal("abc", "abc") is True
    assert cipher.equal("abc", "abd") is False
