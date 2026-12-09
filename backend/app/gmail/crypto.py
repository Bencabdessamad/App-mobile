"""AES-256-GCM encryption of secrets stored at rest (the Gmail refresh token).

Envelope: ``v1.<nonce>.<ciphertext+tag>`` (base64url, no padding). The version tag allows a future
key/algorithm rotation without guessing. The associated data (AAD) binds a ciphertext to its purpose, so
a value encrypted for one field cannot be replayed into another.

Errors never contain the key, the plaintext or the ciphertext.
"""

import base64
import binascii
import os
import secrets
import sys

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

KEY_BYTES = 32  # AES-256
NONCE_BYTES = 12  # 96-bit nonce, the size recommended for GCM
VERSION = "v1"
REFRESH_TOKEN_AAD = b"jobhunter/gmail/refresh-token/v1"


class CryptoError(Exception):
    """Generic, content-free encryption/decryption failure."""


class InvalidKeyError(CryptoError):
    """The configured key is not a base64 value of exactly 32 bytes."""


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def generate_key() -> str:
    """A fresh random key, base64url-encoded (store it in GMAIL_TOKEN_ENCRYPTION_KEY)."""
    return _b64e(os.urandom(KEY_BYTES))


def parse_key(value: str) -> bytes:
    """Decode a configured key (standard or URL-safe base64). Must be exactly 32 bytes."""
    text = value.strip()
    try:
        raw = _b64d(text.replace("+", "-").replace("/", "_"))
    except (binascii.Error, ValueError, UnicodeEncodeError):
        raise InvalidKeyError("the key is not valid base64") from None
    if len(raw) != KEY_BYTES:
        raise InvalidKeyError(f"the key must decode to exactly {KEY_BYTES} bytes (AES-256)")
    return raw


class TokenCipher:
    def __init__(self, key: bytes) -> None:
        if len(key) != KEY_BYTES:
            raise InvalidKeyError(f"the key must be exactly {KEY_BYTES} bytes (AES-256)")
        self._aead = AESGCM(key)

    @classmethod
    def from_encoded_key(cls, value: str) -> "TokenCipher":
        return cls(parse_key(value))

    def encrypt(self, plaintext: str, *, aad: bytes = REFRESH_TOKEN_AAD) -> str:
        nonce = secrets.token_bytes(NONCE_BYTES)  # fresh for every message: never reused with a key
        ciphertext = self._aead.encrypt(nonce, plaintext.encode("utf-8"), aad)
        return f"{VERSION}.{_b64e(nonce)}.{_b64e(ciphertext)}"

    def decrypt(self, envelope: str, *, aad: bytes = REFRESH_TOKEN_AAD) -> str:
        try:
            version, nonce_text, ct_text = envelope.split(".")
            if version != VERSION:
                raise CryptoError("unsupported envelope version")
            nonce, ciphertext = _b64d(nonce_text), _b64d(ct_text)
            if len(nonce) != NONCE_BYTES:
                raise CryptoError("malformed envelope")
            return self._aead.decrypt(nonce, ciphertext, aad).decode("utf-8")
        except CryptoError:
            raise
        except (ValueError, binascii.Error, InvalidTag, UnicodeDecodeError):
            raise CryptoError("decryption failed") from None

    def __repr__(self) -> str:  # never expose key material
        return "TokenCipher(key=<hidden>)"


if __name__ == "__main__":  # python -m app.gmail.crypto  -> prints a new key
    sys.stdout.write(generate_key() + "\n")
