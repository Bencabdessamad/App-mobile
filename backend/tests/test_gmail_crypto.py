"""AES-256-GCM envelope used for the Gmail refresh token (J0: primitives only)."""

import base64
import os

import pytest

from app.gmail.crypto import (
    KEY_BYTES,
    NONCE_BYTES,
    REFRESH_TOKEN_AAD,
    CryptoError,
    InvalidKeyError,
    TokenCipher,
    generate_key,
    parse_key,
)

REFRESH = "1//0gExampleRefreshTokenValue-abc_DEF"  # fake


@pytest.fixture()
def cipher() -> TokenCipher:
    return TokenCipher.from_encoded_key(generate_key())


def test_round_trip(cipher: TokenCipher) -> None:
    envelope = cipher.encrypt(REFRESH)
    assert cipher.decrypt(envelope) == REFRESH
    assert REFRESH not in envelope and envelope.startswith("v1.")


@pytest.mark.parametrize("value", ["", "é" * 500, "x" * 100_000, "line\nbreak\u0000nul"])
def test_round_trip_edge_values(cipher: TokenCipher, value: str) -> None:
    assert cipher.decrypt(cipher.encrypt(value)) == value


def test_every_encryption_uses_a_fresh_nonce(cipher: TokenCipher) -> None:
    envelopes = {cipher.encrypt(REFRESH) for _ in range(200)}
    assert len(envelopes) == 200
    nonces = {e.split(".")[1] for e in envelopes}
    assert len(nonces) == 200
    assert len(base64.urlsafe_b64decode(next(iter(nonces)) + "==")) == NONCE_BYTES


def test_any_modification_is_detected(cipher: TokenCipher) -> None:
    version, nonce, ct = cipher.encrypt(REFRESH).split(".")
    raw = bytearray(base64.urlsafe_b64decode(ct + "=" * (-len(ct) % 4)))
    for i in range(len(raw)):  # flipping any single bit of ciphertext or tag must fail
        tampered = bytearray(raw)
        tampered[i] ^= 0x01
        forged = f"{version}.{nonce}.{base64.urlsafe_b64encode(bytes(tampered)).decode().rstrip('=')}"
        with pytest.raises(CryptoError):
            cipher.decrypt(forged)


def test_wrong_key_is_refused(cipher: TokenCipher) -> None:
    other = TokenCipher.from_encoded_key(generate_key())
    with pytest.raises(CryptoError):
        other.decrypt(cipher.encrypt(REFRESH))


def test_aad_binds_the_value_to_its_purpose(cipher: TokenCipher) -> None:
    envelope = cipher.encrypt(REFRESH, aad=b"another/field")
    with pytest.raises(CryptoError):
        cipher.decrypt(envelope)  # default AAD is the refresh-token purpose
    assert cipher.decrypt(envelope, aad=b"another/field") == REFRESH
    assert REFRESH_TOKEN_AAD.startswith(b"jobhunter/")


@pytest.mark.parametrize("bad", ["", "garbage", "v1.a.b", "v2.AAAA.BBBB", "v1..", "v1.AAAA.BBBB.CCCC", "...", "v1.%%%.%%%"])
def test_malformed_envelopes_are_refused(cipher: TokenCipher, bad: str) -> None:
    with pytest.raises(CryptoError):
        cipher.decrypt(bad)


def test_errors_never_leak_content(cipher: TokenCipher) -> None:
    envelope = cipher.encrypt(REFRESH)
    other = TokenCipher.from_encoded_key(generate_key())
    with pytest.raises(CryptoError) as err:
        other.decrypt(envelope)
    text = f"{err.value!s} {err.value!r}"
    assert REFRESH not in text and envelope not in text
    assert err.value.__cause__ is None  # no chained exception carrying data


def test_key_validation() -> None:
    assert len(parse_key(generate_key())) == KEY_BYTES
    std = base64.b64encode(os.urandom(KEY_BYTES)).decode()  # standard base64 is accepted as well
    assert len(parse_key(std)) == KEY_BYTES
    for bad in ("", "!!!", base64.b64encode(os.urandom(16)).decode(), base64.b64encode(os.urandom(64)).decode()):
        with pytest.raises(InvalidKeyError):
            parse_key(bad)
    with pytest.raises(InvalidKeyError):
        TokenCipher(b"too short")


def test_generated_keys_are_random_and_256_bits() -> None:
    keys = {generate_key() for _ in range(50)}
    assert len(keys) == 50 and all(len(parse_key(k)) == 32 for k in keys)


def test_repr_hides_the_key() -> None:
    key = generate_key()
    assert key not in repr(TokenCipher.from_encoded_key(key)) and "hidden" in repr(TokenCipher.from_encoded_key(key))
