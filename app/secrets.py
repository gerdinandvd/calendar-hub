"""AES-GCM storage for source secrets. Compatibility shim over AesGcmCipher."""

from __future__ import annotations

import os

from app.adapters.crypto.cipher import AesGcmCipher
from app.domain.errors import SecretKeyError

__all__ = ["SecretKeyError", "decrypt", "encrypt", "equal"]


def encrypt(plaintext: str) -> str:
    return _cipher().encrypt(plaintext)


def decrypt(stored: str) -> str:
    return _cipher().decrypt(stored)


def equal(left: str, right: str) -> bool:
    return _cipher().equal(left, right)


def _cipher() -> AesGcmCipher:
    return AesGcmCipher(os.environ.get("HUB_SECRET_KEY", ""))
