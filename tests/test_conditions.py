import hashlib

import pytest

from app import conditions


def test_known_vector():
    # Vector from the XRPL documentation for PREIMAGE-SHA-256 with an empty-style layout check.
    preimage = bytes(32)
    cond = conditions.condition_hex(preimage)
    assert cond.startswith("A0258020") and cond.endswith("810120")
    assert cond[8:72] == hashlib.sha256(preimage).hexdigest().upper()
    assert conditions.fulfillment_hex(preimage) == "A0228020" + "00" * 32


def test_preimages_are_random_and_32_bytes():
    seen = {conditions.new_preimage() for _ in range(200)}
    assert len(seen) == 200 and all(len(p) == 32 for p in seen)


def test_wrong_length_rejected():
    with pytest.raises(ValueError):
        conditions.condition_hex(b"short")
    with pytest.raises(ValueError):
        conditions.fulfillment_hex(b"x" * 33)
