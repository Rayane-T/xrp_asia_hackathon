"""Integration tests against a real node and Postgres (local stack or Devnet).

Skipped automatically when either is unreachable. Run scripts/bootstrap.py first.
Each test states the attack or failure it guards against.
"""
import json
import os
import time
from decimal import Decimal
from pathlib import Path

import pytest
from collections import defaultdict


from app import db, xrpl_client as xc  # noqa: E402
from app.disburse import engine, escrow as esc, keeper, pool  # noqa: E402
from app.secrets_store import KeyStore  # noqa: E402


def _stack_ready() -> bool:
    try:
        xc.ledger_time()
        db.one("SELECT 1 AS ok")
        return KeyStore().has("Keeper")
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _stack_ready(), reason="needs a node, Postgres and bootstrap")
SCORES = {"JP-27-104": 85, "JP-27-107": 65}


@pytest.fixture(scope="module")
def disaster():
    disaster_id = f"TEST-{int(time.time())}"
    summary = engine.run(disaster_id, "typhoon", SCORES, attestation_hash="AB" * 32, simulated=True)
    assert summary["created"] > 0 and summary["failed"] == 0
    return disaster_id


def _open(disaster_id):
    return db.query("SELECT * FROM allocations WHERE disaster_id = %s AND state = 'open' ORDER BY id",
                    (disaster_id,))


def test_every_open_allocation_is_a_real_escrow_with_the_recorded_terms(disaster):
    for row in _open(disaster):
        obj = esc.lookup(row["owner_address"], row["escrow_sequence"])
        assert obj is not None
        assert obj["Destination"] == row["destination"]
        assert obj["Condition"] == row["condition"]
        assert obj["CancelAfter"] == row["cancel_after"]
        assert Decimal(obj["Amount"]["value"]) == row["amount"]


def test_no_aid_money_sits_loose_in_donor_accounts(disaster):
    ks = KeyStore()
    for name in ("DonorNational", "DonorPrefecture", "DonorNGO"):
        assert pool.loose_balance(ks.address(name), ks.meta("issuer")) == 0


def test_memos_carry_no_personal_data(disaster):
    row = _open(disaster)[0]
    household = db.one("SELECT * FROM households WHERE id = %s", (row["household_id"],))
    tx = xc.tx_lookup(row["create_hash"])
    blob = json.dumps(tx)
    body = tx["tx_json"]
    # In a Batch the escrows are inner transactions; a lone escrow is the transaction itself.
    carriers = [inner["RawTransaction"] for inner in body.get("RawTransactions", [])] or [body]
    memos = " ".join(bytes.fromhex(m["Memo"]["MemoData"]).decode()
                     for carrier in carriers for m in carrier.get("Memos", []))
    assert household["household_hash"] in memos  # the salted hash is there
    for secret in (household["address"], household["national_id_hash"]):
        assert secret not in blob and secret not in memos


def test_running_the_same_disaster_twice_creates_nothing_new(disaster):
    before = db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s", (disaster,))["n"]
    again = engine.run(disaster, "typhoon", SCORES, attestation_hash="AB" * 32, simulated=True)
    after = db.one("SELECT count(*) AS n FROM allocations WHERE disaster_id = %s", (disaster,))["n"]
    assert again["created"] == 0 and before == after


def test_household_cap_holds_across_overlapping_disasters(disaster):
    engine.run(disaster + "-B", "typhoon", SCORES, attestation_hash="CD" * 32, simulated=True)
    # The cap applies to grants whose spending windows overlap, so look at the running windows.
    rows = db.query(
        "SELECT household_id, layer, sum(amount) AS total FROM allocations "
        "WHERE state IN ('open', 'released') AND cancel_after > %s AND layer <> 'COMMUNITY' "  # gifts: own cap
        "GROUP BY household_id, layer",
        (xc.ledger_time(),))
    caps = {"NATIONAL": 2000, "PREFECTURE": 800, "NGO": 600}
    assert rows and all(r["total"] <= caps[r["layer"]] for r in rows)


def test_secret_is_not_released_without_identity_verification(disaster):
    row = _open(disaster)[0]
    with pytest.raises(PermissionError):
        keeper.release_household(row["household_id"], is_verified=lambda household: False)
    assert esc.lookup(row["owner_address"], row["escrow_sequence"]) is not None  # still locked


def test_claim_pays_the_survivor_and_only_the_survivor(disaster):
    ks = KeyStore()
    issuer = ks.meta("issuer")
    # Wait until earlier escrows are settled, then open a fresh window so the claim is in time.
    deadline = time.time() + 240
    while _open(disaster) or _open(disaster + "-B"):
        keeper.sweep()
        assert time.time() < deadline
        time.sleep(2)
    fresh = disaster + "-C"
    engine.run(fresh, "typhoon", {"JP-27-104": 85}, attestation_hash="EF" * 32, simulated=True)
    row = _open(fresh)[0]
    before = pool.loose_balance(row["destination"], issuer)
    released = keeper.release_household(row["household_id"], is_verified=lambda household: True)
    assert released
    paid = sum(r["amount"] for r in released)
    assert pool.loose_balance(row["destination"], issuer) == before + paid
    assert pool.loose_balance(ks.address("Keeper"), issuer) == 0


def test_unclaimed_aid_is_cancelled_after_expiry_and_returns_to_the_pool(disaster):
    ks = KeyStore()
    issuer, vault = ks.meta("issuer"), ks.meta("vault_id") or None
    # Only this module's disasters: other grants on the ledger may still be inside their window.
    mine = "SELECT {} FROM allocations WHERE left(disaster_id, %s) = %s AND state = 'open'"
    args = (len(disaster), disaster)
    deadline = time.time() + 120
    while time.time() < deadline:
        keeper.sweep()
        if not db.one(mine.format("count(*) AS n"), args)["n"]:
            break
        time.sleep(2)
    assert db.one(mine.format("count(*) AS n"), args)["n"] == 0
    for row in db.query("SELECT owner_address, escrow_sequence FROM allocations WHERE left(disaster_id, %s) = %s "
                        "AND state = 'expired'", args):
        assert esc.lookup(row["owner_address"], row["escrow_sequence"]) is None
    keeper.reconcile()
    for name in ("DonorNational", "DonorPrefecture", "DonorNGO"):
        assert pool.loose_balance(ks.address(name), issuer) == 0 or vault is None


def test_a_flood_that_follows_the_typhoon_pays_the_difference_and_never_twice(disaster):
    """Two overlapping disasters reach the same ward. The households the typhoon already paid
    receive from the flood only what its amount, with the repeat top-up, adds to what they hold."""
    from app.config import get_settings
    from app.rules import engine as rules_engine
    rules = rules_engine.load_rules(get_settings().rules_path)
    zone = "JP-27-108"
    in_zone = "household_id IN (SELECT id FROM households WHERE zone_code = %s)"
    deadline = time.time() + 120
    while db.one(f"SELECT count(*) AS n FROM allocations WHERE {in_zone} AND (state IN ('pending', 'open') "
                 "OR (state = 'released' AND cancel_after > %s))", (zone, xc.ledger_time()))["n"]:
        keeper.sweep()   # earlier tests' grants in this ward must have run out, or they would count too
        assert time.time() < deadline
        time.sleep(2)
    typhoon, flood = disaster + "-TY", disaster + "-FL"
    first = engine.run(typhoon, "typhoon", {zone: 65}, attestation_hash="1A" * 32, simulated=True)
    assert first["created"] > 0 and first["failed"] == 0 and first["overlap"]["households"] == 0
    held = defaultdict(dict)
    for row in db.query("SELECT household_id, layer, amount FROM allocations WHERE disaster_id = %s "
                        "AND layer <> 'COMMUNITY'", (typhoon,)):
        held[row["household_id"]][row["layer"]] = row["amount"]

    second = engine.run(flood, "flood", {zone: 65}, attestation_hash="1B" * 32, simulated=True)
    assert second["failed"] == 0
    assert second["overlap"]["households"] == len(held)
    assert second["overlap"]["difference"] + second["overlap"]["covered"] == len(held)
    paid = defaultdict(dict)
    for row in db.query("SELECT household_id, layer, amount FROM allocations WHERE disaster_id = %s "
                        "AND layer <> 'COMMUNITY'", (flood,)):
        paid[row["household_id"]][row["layer"]] = row["amount"]
    assert len(paid) == second["overlap"]["difference"] > 0
    for household_id, layers in held.items():
        h = db.one("SELECT * FROM households WHERE id = %s", (household_id,))
        household = rules_engine.Household(
            h["household_hash"], zone, h["members"],
            None if h["need_score"] is None else float(h["need_score"]), h["prior_disasters"])
        alone = {a.layer: a.amount for a in rules_engine.allocate(household, 65, rules, 0)}
        assert layers == alone                                       # the typhoon paid its full amount
        expected = {a.layer: a.amount for a in rules_engine.allocate(household, 65, rules, 0, layers)}
        assert paid.get(household_id, {}) == expected                # the flood paid the difference
        for layer, amount in layers.items():
            total = amount + paid.get(household_id, {}).get(layer, 0)
            assert total <= min(amount * Decimal("1.2"), rules["donors"][layer]["household_cap"])
            assert total < 2 * amount                                # never the two disasters in full
    note = db.one("SELECT body FROM notifications WHERE audience = 'coordinator' AND kind = 'overlap' "
                  "AND left(body, %s) = %s", (len(flood), flood))
    assert note and f"{len(held)} households already held aid" in note["body"]
