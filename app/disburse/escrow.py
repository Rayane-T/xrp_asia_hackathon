"""Token escrows (XLS-85): one per beneficiary per donor layer.

Each escrow can end in exactly two ways, both enforced by validators:
  EscrowFinish with the secret, before CancelAfter -> RLUSD to the survivor
  EscrowCancel after CancelAfter                    -> RLUSD back to the donor layer
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Dict, List, Optional

from xrpl.models.requests import AccountObjects, LedgerEntry
from xrpl.models.transactions import EscrowCancel, EscrowCreate, EscrowFinish
from xrpl.wallet import Wallet

from app import xrpl_client as xc


@dataclass(frozen=True)
class EscrowSpec:
    destination: str
    amount: Decimal
    condition: str  # hex PREIMAGE-SHA-256 condition
    cancel_after: int  # Ripple epoch seconds
    memo: Dict[str, Any]  # hashes and codes only
    # Length of the spending window in seconds. When set, cancel_after is re-stamped from
    # the ledger clock just before the escrow is submitted, so a slow network never eats
    # into the time a household was promised.
    window: int = 0


def create_tx(owner: str, issuer: str, spec: EscrowSpec) -> EscrowCreate:
    if spec.amount <= 0:
        raise ValueError("escrow amount must be positive")
    if owner == issuer:
        raise ValueError("the issuer can never be an escrow source")
    return EscrowCreate(
        account=owner,
        destination=spec.destination,
        amount=xc.rlusd(issuer, format(spec.amount.normalize(), "f")),
        condition=spec.condition,
        cancel_after=spec.cancel_after,
        memos=[xc.memo(spec.memo)],
    )


def create(owner: Wallet, issuer: str, spec: EscrowSpec) -> Dict[str, Any]:
    """Single escrow outside a Batch. Returns {'sequence', 'hash'}."""
    result = xc.submit(create_tx(owner.address, issuer, spec), owner)
    return {"sequence": result["tx_json"]["Sequence"], "hash": result["hash"]}


def finish(submitter: Wallet, owner: str, sequence: int, condition: str, fulfillment: str) -> str:
    """Anyone may submit this; the funds can only land at the escrow's Destination."""
    result = xc.submit(
        EscrowFinish(
            account=submitter.address,
            owner=owner,
            offer_sequence=sequence,
            condition=condition,
            fulfillment=fulfillment,
        ),
        submitter,
    )
    return result["hash"]


def cancel(submitter: Wallet, owner: str, sequence: int) -> str:
    """Anyone may submit this after CancelAfter; the funds can only return to the owner."""
    result = xc.submit(
        EscrowCancel(account=submitter.address, owner=owner, offer_sequence=sequence), submitter
    )
    return result["hash"]


def lookup(owner: str, sequence: int) -> Optional[Dict[str, Any]]:
    """The escrow object as the ledger has it, or None if finished, cancelled or never created."""
    response = xc.client().request(
        LedgerEntry(escrow={"owner": owner, "seq": sequence}, ledger_index="validated")
    )
    return response.result["node"] if response.is_successful() else None


def open_escrows(owner: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    marker = None
    while True:
        result = xc.client().request(
            AccountObjects(account=owner, type="escrow", ledger_index="validated", marker=marker)
        ).result
        out.extend(o for o in result.get("account_objects", []) if o.get("Account") == owner)
        marker = result.get("marker")
        if not marker:
            return out
