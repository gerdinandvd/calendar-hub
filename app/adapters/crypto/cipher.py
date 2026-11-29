"""AES-GCM cipher for ICS Authorization headers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from app.domain.errors import SecretKeyError

_NONCE_BYTES = 12


class AesGcmCipher:
    """Encrypt and decrypt secrets with a 32-byte url-safe base64 key."""

    def __init__(self, secret_key: str) -> None:
        self._key = _decode_key(secret_key)

    def encrypt(self, plaintext: str) -> str:
        aes = AESGCM(self._key)
        nonce = os.urandom(_NONCE_BYTES)
        cipher = aes.encrypt(nonce, plaintext.encode("utf-8"), None)
        return base64.b64encode(nonce + cipher).decode("ascii")

    def decrypt(self, stored: str) -> str:
        try:
            blob = base64.b64decode(stored, validate=True)
            nonce, cipher = blob[:_NONCE_BYTES], blob[_NONCE_BYTES:]
            if len(nonce) != _NONCE_BYTES or not cipher:
                raise ValueError
            plain = AESGCM(self._key).decrypt(nonce, cipher, None)
        except SecretKeyError:
            raise
        except Exception as exc:
            raise SecretKeyError("The secret key is not configured.") from exc
        return plain.decode("utf-8")

    def equal(self, left: str, right: str) -> bool:
        digest = hashlib.sha256
        return hmac.compare_digest(
            digest(left.encode("utf-8")).digest(),
            digest(right.encode("utf-8")).digest(),
        )


def _decode_key(raw: str) -> bytes:
    text = raw.strip()
    if not text:
        raise SecretKeyError("The secret key is not configured.")
    try:
        key = base64.urlsafe_b64decode(text)
    except Exception as exc:
        raise SecretKeyError("The secret key is not configured.") from exc
    if len(key) != 32:
        raise SecretKeyError("The secret key is not configured.")
    return key
