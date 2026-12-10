"""Gifts from private people against a real node and Postgres (local stack or Devnet).

Skipped automatically when either is unreachable. Run scripts/bootstrap.py first.
"""
import time
from decimal import Decimal

import pytest

from app import db, xrpl_client as xc
from app.disburse import engine, escrow as esc, gifts, keeper, pool
from app.secrets_store import KeyStore

ZONE = "JP-27-104"


def _stack_ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok FROM gifts LIMIT 1")
        return KeyStore().has("DonorCommunity") and KeyStore().has(gifts.GIVER)
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _stack_ready(), reason="needs a node, Postgres with gifts, and bootstrap")


@pytest.fixture(scope="module")
def late_gift():
    """A disaster is paid by the rules. Later, someone who saw the damage gives for that ward."""
    disaster_id = f"GIFT-{int(time.time())}"
    summary = engine.run(disaster_id, "typhoon", {ZONE: 85}, attestation_hash="AB" * 32, simulated=True)
    assert summary["created"] > 0
    tx_hash = gifts.give("300", "Aiko Tanaka", disaster_id, ZONE)
    gifts.intake()
    return {"disaster": disaster_id, "hash": tx_hash,
            "gift": db.one("SELECT * FROM gifts WHERE tx_hash = %s", (tx_hash,))}


def _rows(late_gift):
    return db.query("SELECT * FROM allocations WHERE disaster_id = %s AND layer = 'COMMUNITY' AND tranche = %s "
                    "ORDER BY id", (late_gift["disaster"], gifts.OPEN_TRANCHE + late_gift["gift"]["id"]))


def test_the_gift_is_a_payment_on_the_ledger_with_its_destination_in_the_memo(late_gift):
    tx = xc.tx_lookup(late_gift["hash"])
    body = tx.get("tx_json") or tx
    assert tx["validated"] and body["Destination"] == KeyStore().address("DonorCommunity")
    assert {"p": "gift", "d": late_gift["disaster"], "z": ZONE, "n": "Aiko Tanaka"} in xc.decode_memos(body)
    gift = late_gift["gift"]
    assert gift["state"] == "distributed" and gift["zone_code"] == ZONE and gift["amount"] == Decimal("300.00")
    if KeyStore().meta("vault_id"):
        assert xc.tx_lookup(gift["deposit_hash"])["validated"]


def test_each_share_is_a_real_escrow_for_a_household_of_that_ward(late_gift):
    rows = _rows(late_gift)
    assert rows and all(r["state"] == "open" for r in rows)
    assert Decimal("299") < sum(r["amount"] for r in rows) <= Decimal("300")
    owner = KeyStore().address("DonorCommunity")
    for row in rows:
        obj = esc.lookup(owner, row["escrow_sequence"])
        assert obj is not None and obj["Destination"] == row["destination"]
        assert obj["Condition"] == row["condition"] and Decimal(obj["Amount"]["value"]) == row["amount"]
        assert db.one("SELECT zone_code FROM households WHERE id = %s", (row["household_id"],))["zone_code"] == ZONE


def test_no_gift_money_sits_loose_and_a_second_intake_shares_nothing_twice(late_gift):
    ks = KeyStore()
    before = len(_rows(late_gift))
    assert gifts.intake() == [] and len(_rows(late_gift)) == before
    if ks.meta("vault_id"):
        assert pool.loose_balance(ks.address("DonorCommunity"), ks.meta("issuer")) == 0


def test_a_verified_household_claims_its_share_with_its_other_grants(late_gift):
    row = _rows(late_gift)[0]
    issuer = KeyStore().meta("issuer")
    before = pool.loose_balance(row["destination"], issuer)
    released = keeper.release_household(row["household_id"], is_verified=lambda household: True)
    assert any(r["layer"] == "COMMUNITY" and r["amount"] == row["amount"] for r in released)
    assert pool.loose_balance(row["destination"], issuer) == before + sum(r["amount"] for r in released)


def test_an_unclaimed_share_returns_to_the_community_layer_not_to_the_operator(late_gift):
    ks = KeyStore()
    issuer, vault = ks.meta("issuer"), ks.meta("vault_id") or None
    address = ks.address("DonorCommunity")
    unclaimed = sum(r["amount"] for r in _rows(late_gift) if r["state"] == "open")
    assert unclaimed > 0
    held = pool.position(address, issuer, vault)
    before = held.in_vault if vault else held.loose
    deadline = time.time() + 180
    while any(r["state"] == "open" for r in _rows(late_gift)):
        keeper.sweep()
        assert time.time() < deadline
        time.sleep(2)
    keeper.reconcile()
    held = pool.position(address, issuer, vault)
    after = held.in_vault if vault else held.loose
    assert abs(after - before - unclaimed) < Decimal("0.01")
    assert pool.loose_balance(ks.address("Keeper"), issuer) == 0


def test_a_donor_adds_funds_to_its_layer_long_after_the_first_funding():
    ks = KeyStore()
    issuer, vault = ks.meta("issuer"), ks.meta("vault_id") or None
    address = ks.address("DonorNGO")
    held = pool.position(address, issuer, vault)
    before = held.in_vault if vault else held.loose
    tx_hash = gifts.add_funds("NGO", "DonorNGO", "250")
    assert xc.tx_lookup(tx_hash)["validated"]
    held = pool.position(address, issuer, vault)
    assert abs((held.in_vault if vault else held.loose) - before - Decimal("250")) < Decimal("0.01")
    if vault:
        assert held.loose == 0
