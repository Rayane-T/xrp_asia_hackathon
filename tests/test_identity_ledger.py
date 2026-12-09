"""Ledger tests for the identity gate. Skipped without a node, Postgres and bootstrap."""
import time

import pytest

from app import db, registry, xrpl_client as xc
from app.disburse import engine, escrow as esc
from app.identity import credentials as cred, verify
from app.secrets_store import KeyStore


def _ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("IdentityBridge")
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs a node, Postgres and bootstrap")


def _national_id(household_id):
    hh = db.one("SELECT household_hash FROM households WHERE id = %s", (household_id,))["household_hash"]
    return next(r["national_id"] for r in registry.synthetic_households()
                if registry.salted_hash("household", r["key"]) == hh)


@pytest.fixture(scope="module")
def fresh():
    """A household with open escrows and no credential yet."""
    ks = KeyStore()
    bridge = ks.address("IdentityBridge")
    disaster = f"ID-{int(time.time())}"
    engine.run(disaster, "earthquake", {"JP-17-202": 85, "JP-17-204": 85, "JP-17-205": 85, "JP-17-463": 85},
               attestation_hash="AA" * 32, simulated=True)
    for row in db.query("SELECT * FROM allocations WHERE disaster_id = %s AND state = 'open' ORDER BY id",
                        (disaster,)):
        if not cred.is_valid(row["destination"], bridge, cred.RELIEF_VERIFIED):
            return row
    pytest.skip("every funded household is already verified on this ledger")


def test_claim_without_credential_is_refused_and_escrow_stays_locked(fresh):
    with pytest.raises(PermissionError):
        verify.claim(fresh["household_id"])
    assert esc.lookup(fresh["owner_address"], fresh["escrow_sequence"]) is not None


def test_wrong_national_id_or_failed_face_check_issues_nothing(fresh):
    ks = KeyStore()
    for national_id, face in (("SYN-000000000000", True), (_national_id(fresh["household_id"]), False)):
        with pytest.raises(PermissionError):
            verify.verify_and_issue(fresh["household_id"], national_id, face_ok=face)
    assert cred.lookup(fresh["destination"], ks.address("IdentityBridge"), cred.RELIEF_VERIFIED) is None


def test_issued_but_unaccepted_credential_does_not_count(fresh):
    ks = KeyStore()
    other = db.one("SELECT * FROM households WHERE wallet_address IS NOT NULL AND id <> %s "
                   "AND status = 'active' ORDER BY id DESC LIMIT 1", (fresh["household_id"],))
    bridge = ks.wallet("IdentityBridge")
    if cred.lookup(other["wallet_address"], bridge.address, cred.RELIEF_VERIFIED) is None:
        cred.issue(bridge, other["wallet_address"], cred.RELIEF_VERIFIED)
        assert not cred.is_valid(other["wallet_address"], bridge.address, cred.RELIEF_VERIFIED)
        assert not verify.credential_on_ledger(other)


def test_unregistered_delegate_cannot_carry_the_proof(fresh):
    with pytest.raises(PermissionError):
        verify.verify_and_issue(fresh["household_id"], _national_id(fresh["household_id"]), True,
                                delegate="Delegate")


def test_correct_id_check_puts_credential_on_ledger_and_claim_succeeds(fresh):
    ks = KeyStore()
    verify.verify_and_issue(fresh["household_id"], _national_id(fresh["household_id"]), face_ok=True)
    assert cred.is_valid(fresh["destination"], ks.address("IdentityBridge"), cred.RELIEF_VERIFIED)
    released = verify.claim(fresh["household_id"])
    assert released and esc.lookup(fresh["owner_address"], fresh["escrow_sequence"]) is None


def test_held_and_rejected_households_received_no_escrow():
    # The pre-check normally runs at each disaster; run it here so the test does not depend on order.
    from app.fraud import precheck
    from app.rules.engine import load_rules
    import os
    precheck.apply(load_rules(os.environ["RULES_PATH"]))
    rows = db.query("SELECT count(*) AS n FROM allocations a JOIN households h ON h.id = a.household_id "
                    "WHERE h.status <> 'active' AND a.state = 'open' "
                    # a household rejected after payout (post-hoc fraud) may still have a locked,
                    # unreleasable escrow that simply expires: only the pre-check is tested here
                    "AND COALESCE(h.status_reason, '') NOT LIKE '%%denylist%%'")
    assert rows[0]["n"] == 0
    assert db.one("SELECT count(*) AS n FROM households WHERE status = 'rejected'")["n"] >= 1
    assert db.one("SELECT count(*) AS n FROM households WHERE status = 'hold'")["n"] >= 4
