"""On-ledger identity proof (Credentials, XLS-70).

IdentityBridge (the mock government) issues RELIEF_VERIFIED to a survivor's wallet
after the ID check; the wallet accepts it. The verification service releases an
escrow secret only after reading the accepted, unexpired credential back from a
validated ledger, so "was this person verified" is a public fact, not a row we own.
"""
from __future__ import annotations

from typing import Any, Dict, Optional

from xrpl.models.requests import LedgerEntry
from xrpl.models.transactions import CredentialAccept, CredentialCreate
from xrpl.wallet import Wallet

from app import xrpl_client as xc

RELIEF_VERIFIED = "RELIEF_VERIFIED"
RELIEF_DELEGATE = "RELIEF_DELEGATE"
LSF_ACCEPTED = 0x00010000
DEFAULT_TTL = 30 * 86400


def _hex(text: str) -> str:
    return text.encode().hex().upper()


def lookup(subject: str, issuer: str, credential_type: str) -> Optional[Dict[str, Any]]:
    response = xc.client().request(
        LedgerEntry(
            credential={"subject": subject, "issuer": issuer, "credential_type": _hex(credential_type)},
            ledger_index="validated",
        )
    )
    return response.result["node"] if response.is_successful() else None


def is_valid(subject: str, issuer: str, credential_type: str) -> bool:
    """True only if the credential exists, was accepted by the subject and has not expired."""
    node = lookup(subject, issuer, credential_type)
    if node is None or not node.get("Flags", 0) & LSF_ACCEPTED:
        return False
    expiration = node.get("Expiration")
    return expiration is None or expiration > xc.ledger_time()


def issue(issuer: Wallet, subject: str, credential_type: str, uri: str = "", ttl: int = DEFAULT_TTL) -> Optional[str]:
    """Issuer side. Returns the transaction hash, or None if it already exists."""
    if lookup(subject, issuer.address, credential_type) is not None:
        return None
    result = xc.submit(
        CredentialCreate(
            account=issuer.address,
            subject=subject,
            credential_type=_hex(credential_type),
            expiration=xc.ledger_time() + ttl,
            uri=_hex(uri) if uri else None,
        ),
        issuer,
    )
    return result["hash"]


def accept(subject: Wallet, issuer: str, credential_type: str) -> Optional[str]:
    """Subject side. Returns the transaction hash, or None if already accepted."""
    node = lookup(subject.address, issuer, credential_type)
    if node is not None and node.get("Flags", 0) & LSF_ACCEPTED:
        return None
    result = xc.submit(
        CredentialAccept(account=subject.address, issuer=issuer, credential_type=_hex(credential_type)),
        subject,
    )
    return result["hash"]
