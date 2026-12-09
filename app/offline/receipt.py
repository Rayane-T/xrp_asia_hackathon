"""Receipt sent back to the phone through the mesh.

Without it a survivor with no network would sign a claim and never learn what happened.
The gateway answers every authentic claim with a short receipt signed by the identity
bridge, the one key the phone already knows from enrolment: either what was released
(layer, amount, start of the ledger transaction hash) or why it was refused, so the phone
can say "paid", or "go to the desk and enrol again", instead of retrying for ever.

The receipt repeats the claim's nonce, so an old receipt cannot be passed off as the
answer to a new claim, and a relay cannot forge one (signature) or read one (it travels
sealed, see sealed.py).
"""
from __future__ import annotations

import json
import time
from decimal import Decimal
from typing import Any, Dict, List, Mapping, Optional

from xrpl.core import keypairs
from xrpl.wallet import Wallet

VERSION = 1
MAX_RECEIPT_BYTES = 1024
HASH_PREFIX = 16  # enough to find the transaction in an explorer, short enough for the radio


class InvalidReceipt(Exception):
    """Forged, altered, or not the answer to this claim."""


def _body(fields: Mapping[str, Any]) -> bytes:
    return json.dumps(fields, sort_keys=True, separators=(",", ":")).encode()


def build(signer: Wallet, nonce: str, released: List[Mapping[str, Any]] = (), accept_hash: Optional[str] = None,
          refusal: str = "") -> bytes:
    """Gateway side. `released` rows carry layer, amount and hash. A refusal carries the reason."""
    fields: Dict[str, Any] = {
        "v": VERSION, "n": nonce, "t": int(time.time()), "ok": 0 if refusal else 1, "pk": signer.public_key,
        "rel": [[str(r["layer"]), format(Decimal(str(r["amount"])).normalize(), "f"), str(r["hash"])[:HASH_PREFIX]]
                for r in released],
    }
    if refusal:
        fields["why"] = refusal[:160]
    if accept_hash:
        fields["acc"] = accept_hash[:HASH_PREFIX]
    fields["sig"] = keypairs.sign(_body(fields), signer.private_key)
    return _body(fields)


def verify(raw: bytes, expected_signer: str, nonce: str) -> Dict[str, Any]:
    """Phone side. Returns {'ok', 'released': [(layer, amount, hash prefix)], 'total', 'why', 'accept'}."""
    if len(raw) > MAX_RECEIPT_BYTES:
        raise InvalidReceipt("receipt too large")
    try:
        fields = json.loads(raw.decode())
        signature = bytes.fromhex(fields.pop("sig"))
        public_key = fields["pk"]
        good = (keypairs.derive_classic_address(public_key) == expected_signer
                and keypairs.is_valid_message(_body(fields), signature, public_key))
        released = [(str(layer), Decimal(amount), str(tx)) for layer, amount, tx in fields["rel"]]
    except Exception as exc:
        raise InvalidReceipt("receipt is not well formed") from exc
    if not good:
        raise InvalidReceipt("receipt is not signed by the identity bridge")
    if fields.get("v") != VERSION or fields.get("n") != nonce:
        raise InvalidReceipt("receipt answers another claim")
    return {"ok": bool(fields.get("ok")), "released": released, "total": sum(a for _, a, _ in released),
            "why": str(fields.get("why", "")), "accept": fields.get("acc")}
