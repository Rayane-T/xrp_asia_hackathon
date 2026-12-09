"""PREIMAGE-SHA-256 crypto-conditions (RFC draft-thomas-crypto-conditions-04).

Hand-rolled because the encoding for a 32-byte preimage is fixed and tiny, and
this avoids an unmaintained dependency in the path that guards the money.
"""
from __future__ import annotations

import hashlib
import secrets

PREIMAGE_LEN = 32


def new_preimage() -> bytes:
    """32 bytes from the operating system's CSPRNG."""
    return secrets.token_bytes(PREIMAGE_LEN)


def condition_hex(preimage: bytes) -> str:
    if len(preimage) != PREIMAGE_LEN:
        raise ValueError("preimage must be 32 bytes")
    digest = hashlib.sha256(preimage).digest()
    # A0 25 | 80 20 <fingerprint> | 81 01 20 (cost = preimage length = 32)
    return ("A0258020" + digest.hex() + "810120").upper()


def fulfillment_hex(preimage: bytes) -> str:
    if len(preimage) != PREIMAGE_LEN:
        raise ValueError("preimage must be 32 bytes")
    # A0 22 | 80 20 <preimage>
    return ("A0228020" + preimage.hex()).upper()
