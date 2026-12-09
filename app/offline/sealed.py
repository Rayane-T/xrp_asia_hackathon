"""Encryption of a claim while it is relayed.

A claim names a household (by its salted hash) and a wallet. Relays are strangers'
phones and unattended boxes, so the packet is sealed for the gateway before it leaves the
phone: relays carry ciphertext and learn nothing about who is claiming.

The phone learns the gateway's public key at enrolment. For each claim it makes a fresh
key pair (X25519), derives two keys from the shared secret, encrypts the claim with the
first (ChaCha20-Poly1305) and keeps the second, which only it and the gateway can
compute, to read the receipt that comes back.

    sealed claim   = version (1 byte) | phone's ephemeral public key (32) | ciphertext + tag
    sealed receipt = nonce (12 bytes) | ciphertext + tag
"""
from __future__ import annotations

import os
from typing import Tuple

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
from cryptography.hazmat.primitives.ciphers.aead import ChaCha20Poly1305
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

VERSION = b"\x01"
OVERHEAD = 1 + 32 + 16
_RAW = (serialization.Encoding.Raw, serialization.PublicFormat.Raw)


class SealError(Exception):
    """Not a sealed message for this key, or it was altered on the way."""


def _derive(material: bytes, salt: bytes, info: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=salt, info=info).derive(material)


def gateway_private_key(secret: bytes) -> X25519PrivateKey:
    """The gateway's key, derived from its own long-term secret so there is nothing new to store."""
    return X25519PrivateKey.from_private_bytes(_derive(secret, b"relief/offline", b"gateway/x25519"))


def public_bytes(private: X25519PrivateKey) -> bytes:
    return private.public_key().public_bytes(*_RAW)


def _keys(shared: bytes, ephemeral_public: bytes, gateway_public: bytes) -> Tuple[bytes, bytes]:
    salt = ephemeral_public + gateway_public
    return _derive(shared, salt, b"relief/claim"), _derive(shared, salt, b"relief/receipt")


def seal(plaintext: bytes, gateway_public: bytes) -> Tuple[bytes, bytes]:
    """Phone side. Returns (sealed claim, the key that will open the receipt)."""
    ephemeral = X25519PrivateKey.generate()
    ephemeral_public = public_bytes(ephemeral)
    shared = ephemeral.exchange(X25519PublicKey.from_public_bytes(gateway_public))
    claim_key, receipt_key = _keys(shared, ephemeral_public, gateway_public)
    header = VERSION + ephemeral_public
    # A fresh key per message, used once: a fixed nonce is safe here.
    return header + ChaCha20Poly1305(claim_key).encrypt(b"\x00" * 12, plaintext, header), receipt_key


def open_claim(sealed: bytes, private: X25519PrivateKey) -> Tuple[bytes, bytes]:
    """Gateway side. Returns (claim, the key to seal the receipt with)."""
    if len(sealed) < OVERHEAD or sealed[:1] != VERSION:
        raise SealError("not a sealed claim")
    header, ciphertext = sealed[:33], sealed[33:]
    try:
        shared = private.exchange(X25519PublicKey.from_public_bytes(header[1:]))
        claim_key, receipt_key = _keys(shared, header[1:], public_bytes(private))
        return ChaCha20Poly1305(claim_key).decrypt(b"\x00" * 12, ciphertext, header), receipt_key
    except (InvalidTag, ValueError) as exc:
        raise SealError("sealed claim cannot be opened: wrong gateway or altered in transit") from exc


def seal_receipt(plaintext: bytes, receipt_key: bytes) -> bytes:
    nonce = os.urandom(12)
    return nonce + ChaCha20Poly1305(receipt_key).encrypt(nonce, plaintext, b"receipt")


def open_receipt(sealed: bytes, receipt_key: bytes) -> bytes:
    try:
        return ChaCha20Poly1305(receipt_key).decrypt(sealed[:12], sealed[12:], b"receipt")
    except (InvalidTag, ValueError) as exc:
        raise SealError("receipt cannot be opened") from exc
