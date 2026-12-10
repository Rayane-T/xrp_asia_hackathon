"""Verification service: the only component allowed to decide that a secret may be released.

Flow for a survivor:  ID check (simulated Face ID + registry id)  ->  credential issued
and accepted on the ledger  ->  credential read back  ->  escrows finished.
A delegate (town hall, evacuation centre) can carry the proof for someone offline;
the money still lands only in the survivor's own wallet.
"""
from __future__ import annotations

import hmac
from typing import Any, Dict, List, Optional

from app import db, registry
from app.disburse import keeper
from app.identity import credentials as cred
from app.secrets_store import KeyStore


def id_check(household: dict, national_id: str, face_ok: bool) -> bool:
    """Simulated ID check: the presented id must hash to the registry's value.

    Constant-time comparison; the raw id is not stored or logged.
    """
    if not face_ok or household["status"] != "active":
        return False
    presented = registry.salted_hash("nid", national_id)
    return hmac.compare_digest(presented, household["national_id_hash"])


def verify_and_issue(household_id: int, national_id: str, face_ok: bool,
                     delegate: Optional[str] = None) -> Dict[str, Any]:
    """Run the ID check and, if it passes, put the credential on the ledger."""
    ks = KeyStore()
    household = db.one("SELECT * FROM households WHERE id = %s", (household_id,))
    if household is None:
        raise LookupError("unknown household")
    bridge = ks.wallet("IdentityBridge")
    if delegate is not None:
        if household["delegate_id"] != delegate or not ks.has(delegate):
            raise PermissionError("this delegate is not registered for the household")
        if not cred.is_valid(ks.address(delegate), bridge.address, cred.RELIEF_DELEGATE):
            raise PermissionError("delegate holds no valid RELIEF_DELEGATE credential")
    if not id_check(household, national_id, face_ok):
        db.execute(
            "INSERT INTO fraud_events (household_id, stage, rule, score, outcome, detail) "
            "VALUES (%s, 'precheck', 'id_check_failed', 0, 'flag', %s)",
            (household_id, "via delegate" if delegate else "direct"),
        )
        raise PermissionError("ID check failed")
    return issue_and_accept(household_id)


def issue_and_accept(household_id: int) -> Dict[str, Any]:
    """Put the credential on the ledger. The caller has already decided that the person is who
    they say: the simulated check above, or the identity provider (app/identity/kyc.py)."""
    ks = KeyStore()
    bridge = ks.wallet("IdentityBridge")
    wallet = ks.wallet(f"Household-{household_id}")
    issued = cred.issue(bridge, wallet.address, cred.RELIEF_VERIFIED, uri=f"relief:household:{household_id}")
    accepted = cred.accept(wallet, bridge.address, cred.RELIEF_VERIFIED)
    return {"issued": issued, "accepted": accepted}


def credential_on_ledger(household: dict) -> bool:
    """The gate passed to the keeper: reads the ledger, trusts nothing else."""
    ks = KeyStore()
    if household["status"] != "active" or not household["wallet_address"]:
        return False
    return cred.is_valid(household["wallet_address"], ks.address("IdentityBridge"), cred.RELIEF_VERIFIED)


def claim(household_id: int) -> List[Dict[str, Any]]:
    """Finish the household's open escrows, if and only if its credential is on the ledger."""
    return keeper.release_household(household_id, is_verified=credential_on_ledger)


def register_delegate(name: str = "Delegate") -> Optional[str]:
    ks = KeyStore()
    bridge = ks.wallet("IdentityBridge")
    issued = cred.issue(bridge, ks.address(name), cred.RELIEF_DELEGATE, uri="relief:delegate")
    cred.accept(ks.wallet(name), bridge.address, cred.RELIEF_DELEGATE)
    return issued
