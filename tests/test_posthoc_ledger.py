"""Post-hoc fraud on a ledger: flag, freeze, clawback. Skipped without a node, Postgres and bootstrap."""
import time
from decimal import Decimal
from pathlib import Path

import pytest
from xrpl.models.transactions import Payment, TrustSet, TrustSetFlag

from app import db, registry, xrpl_client as xc
from app.disburse import engine, pool
from app.fraud import posthoc, precheck
from app.identity import verify
from app.rules.engine import load_rules
from app.secrets_store import KeyStore

RULES = load_rules(Path(__file__).resolve().parent.parent / "rules.yaml")


def _ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("Collector")
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _ready(), reason="needs a node, Postgres and bootstrap")


def _national_id(household_hash):
    return next(r["national_id"] for r in registry.synthetic_households()
                if registry.salted_hash("household", r["key"]) == household_hash)


def test_mules_forwarding_to_a_collector_are_flagged_frozen_and_clawed_back():
    ks = KeyStore()
    issuer = ks.meta("issuer")
    collector = ks.wallet("Collector")
    # A previous run may have left the collector frozen: start from an unfrozen line.
    xc.submit(TrustSet(account=ks.address("Issuer"), flags=TrustSetFlag.TF_CLEAR_FREEZE,
                       limit_amount=xc.rlusd(collector.address, "0")), ks.wallet("Issuer"))
    precheck.apply(RULES)  # wallets denylisted by an earlier run are no longer candidates
    # Wait until earlier grants in the zone have run their course, so the caps are free again.
    deadline = time.time() + 90
    while db.one("SELECT count(*) AS n FROM allocations a JOIN households h ON h.id = a.household_id "
                 "WHERE h.zone_code = 'JP-13-101' AND a.cancel_after > %s", (xc.ledger_time(),))["n"]:
        assert time.time() < deadline
        time.sleep(3)
    candidates = db.query("SELECT * FROM households WHERE status = 'active' AND zone_code = 'JP-13-101' "
                          "AND wallet_address IS NOT NULL ORDER BY id")
    if len(candidates) < 2:
        pytest.skip("not enough clean households left in the test zone on this ledger")
    engine.run(f"MULE-{int(time.time())}", "earthquake", {"JP-13-101": 85}, attestation_hash="AC" * 32,
               simulated=True)
    mules = candidates[:2]
    for h in mules:  # both are genuinely verified and paid ...
        verify.verify_and_issue(h["id"], _national_id(h["household_hash"]), face_ok=True)
        assert verify.claim(h["id"])
        wallet = ks.wallet(f"Household-{h['id']}")
        balance = pool.loose_balance(wallet.address, issuer)
        xc.submit(Payment(account=wallet.address, destination=collector.address,  # ... then forward it all
                          amount=xc.rlusd(issuer, format(balance.normalize(), "f"))), wallet)
    held = pool.loose_balance(collector.address, issuer)
    assert held > 0

    flagged = posthoc.scan(RULES)
    assert collector.address in flagged
    assert {h["wallet_address"] for h in mules} <= set(flagged[collector.address]["sources"])

    # A flag alone denies nobody: the households stay active until the coordinator confirms.
    precheck.apply(RULES)
    assert all(r["status"] == "active" for r in db.query(
        "SELECT status FROM households WHERE id = ANY(%s)", ([h["id"] for h in mules],)))

    xc.submit(Payment(account=ks.wallet("Issuer").address, destination=collector.address,
                      amount=xc.rlusd(issuer, "7")), ks.wallet("Issuer"))  # the wallet's own money
    out = posthoc.confirm(collector.address, RULES)
    with pytest.raises(xc.TxFailed):  # a frozen wallet cannot move the token on
        xc.submit(Payment(account=collector.address, destination=mules[0]["wallet_address"],
                          amount=xc.rlusd(issuer, "1")), collector)
    # Only what was traced is taken back; the wallet's own 7 stay.
    # (On a ledger with history the traced total also counts earlier runs, hence the min.)
    taken = out["clawback"]["amount"]
    assert taken == min(held + 7, flagged[collector.address]["total"]) and taken >= held
    assert pool.loose_balance(collector.address, issuer) == held + 7 - taken

    precheck.apply(RULES)
    after = db.query("SELECT status, status_reason FROM households WHERE id = ANY(%s)",
                     ([h["id"] for h in mules],))
    assert all(r["status"] == "rejected" and "wallet_on_denylist" in r["status_reason"] for r in after)
