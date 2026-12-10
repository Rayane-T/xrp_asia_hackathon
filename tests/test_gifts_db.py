"""Gifts through the database, with the ledger replaced by a small fake: received once, pooled,
shared among the right households, capped, and shared again when they come back unclaimed.
Needs Postgres with the schema (gifts included); no ledger."""
import json
import uuid
from decimal import Decimal as D

import pytest
from xrpl.wallet import Wallet

from app import db, xrpl_client as xc
from app.disburse import engine, gifts, keeper, pool
from app.secrets_store import KeyStore, generate_key

ZONE, OTHER, CALM = "JP-27-104", "JP-27-107", "JP-27-125"


def _ready() -> bool:
    try:
        db.one("SELECT 1 AS ok FROM gifts LIMIT 1")
        return True
    except Exception:
        return False


def _real_stack() -> bool:
    """A node and a bootstrapped keystore: this database then mirrors a real ledger."""
    try:
        xc.ledger_time()
        return KeyStore().has("Keeper")
    except Exception:
        return False


# These tests write escrows that exist on no ledger. In a database that mirrors a real one they
# would break the ledger tests and the keeper (and be broken by them): there,
# tests/test_gifts_ledger.py covers the same ground for real.
pytestmark = [pytest.mark.skipif(not _ready(), reason="needs Postgres with the gifts table"),
              pytest.mark.skipif(_ready() and _real_stack(),
                                 reason="this database mirrors a real ledger: see tests/test_gifts_ledger.py")]


class Ledger:
    """What the code asks of the ledger here: the community layer's money and its incoming payments."""

    def __init__(self):
        self.loose, self.vault, self.payments, self.created, self.n = D(0), D(0), [], [], 0
        # After the gifts of earlier runs, and still a number a node would accept as a ledger index.
        self.base = int(db.one("SELECT COALESCE(max(ledger_index), 0) AS n FROM gifts")["n"])

    def pay(self, amount, memo=None, sender="rGIVER"):
        self.n += 1
        self.loose += D(amount)
        tx = {"Account": sender, "hash": f"{uuid.uuid4().hex.upper()}{self.n:032d}", "delivered": D(amount),
              "ledger_index": self.base + self.n, "Memos": [{"Memo": {
                  "MemoType": b"relief/v1".hex().upper(),
                  "MemoData": json.dumps({"p": "gift", **(memo or {})}).encode().hex().upper()}}]}
        self.payments.append(tx)
        return tx["hash"]


@pytest.fixture()
def world(tmp_path, monkeypatch):
    monkeypatch.setenv("KEYSTORE_PATH", str(tmp_path / "keystore.json"))
    monkeypatch.setenv("SECRETS_KEY", generate_key())
    ks = KeyStore()
    ks.put("DonorCommunity", Wallet.create())
    ks.set_meta("issuer", "rISSUER")
    ks.set_meta("vault_id", "VAULT")
    ledger = Ledger()
    address = ks.address("DonorCommunity")

    def deposit(wallet, vault_id, issuer, amount):
        ledger.vault += D(amount)
        ledger.loose -= D(amount)
        return "DEPOSIT" + uuid.uuid4().hex.upper()

    def fund_and_create(wallet, issuer, specs, vault_id, mode):
        ledger.vault -= sum(s.amount for s in specs)
        ledger.created.extend(specs)
        return [{"ok": True, "sequence": len(ledger.created) + i, "hash": None, "batch_hash": "BATCH",
                 "cancel_after": s.cancel_after} for i, s in enumerate(specs)]

    monkeypatch.setattr(gifts, "_incoming", lambda addr, issuer, since: [
        dict(t) for t in ledger.payments if t["ledger_index"] >= since])
    monkeypatch.setattr(pool, "loose_balance", lambda addr, issuer: ledger.loose)
    monkeypatch.setattr(pool, "deposit", deposit)
    monkeypatch.setattr(pool, "position", lambda addr, issuer, vault: pool.Position(
        addr, ledger.loose, 0, ledger.vault, ledger.vault))
    monkeypatch.setattr(gifts.xc, "ledger_time", lambda: 900_000_000)
    monkeypatch.setattr(engine.xc, "reserve_capacity", lambda addr: 200)
    monkeypatch.setattr(engine.batch, "fund_and_create", fund_and_create)

    # A disaster that paid two wards (tier 3 and tier 2) and left a third one alone.
    disaster_id = f"TY-T{uuid.uuid4().hex[:10].upper()}"
    for code, name in ((ZONE, "Konohana"), (OTHER, "Minato"), (CALM, "Suminoe")):
        db.execute("INSERT INTO zones (zone_code, name, prefecture) VALUES (%s, %s, 'JP-27') ON CONFLICT DO NOTHING",
                   (code, name))
    db.execute("INSERT INTO disasters (id, hazard, attestation_hash, rules_hash, simulated) "
               "VALUES (%s, 'typhoon', %s, 'rh', true)", (disaster_id, "AB" * 32))
    for code, score, tier in ((ZONE, 85, 3), (OTHER, 65, 2), (CALM, 20, 0)):
        db.execute("INSERT INTO zone_scores (disaster_id, zone_code, score, tier) VALUES (%s, %s, %s, %s)",
                   (disaster_id, code, score, tier))
    tag = uuid.uuid4().hex
    ids = {}
    for key, code, members, status in (("big", ZONE, 5, "active"), ("one", ZONE, 1, "active"),
                                       ("held", ZONE, 1, "hold"), ("other", OTHER, 1, "active"),
                                       ("calm", CALM, 1, "active")):
        ids[key] = db.one(
            "INSERT INTO households (household_hash, national_id_hash, zone_code, address, members, "
            "wallet_address, status) VALUES (%s, %s, %s, 'x', %s, %s, %s) RETURNING id",
            (f"{tag}-{key}", f"{tag}-{key}", code, members, f"rWALLET{key}", status))["id"]
    yield {"ledger": ledger, "disaster": disaster_id, "ids": ids, "address": address}
    # Leave nothing a later test's share-out could reach.
    db.execute("UPDATE households SET status = 'rejected' WHERE id = ANY(%s)", (list(ids.values()),))
    db.execute("UPDATE gifts SET state = 'distributed' WHERE state <> 'distributed'")


def rows(world, **where):
    sql = "SELECT * FROM allocations WHERE disaster_id = %s AND layer = 'COMMUNITY'"
    params = [world["disaster"]]
    for key, value in where.items():
        sql += f" AND {key} = %s"
        params.append(value)
    return db.query(sql + " ORDER BY id", params)


def test_a_gift_for_a_ward_reaches_its_active_households_only_and_is_recorded_once(world):
    ledger, ids = world["ledger"], world["ids"]
    tx_hash = ledger.pay("300", {"d": world["disaster"], "z": ZONE, "n": "Aiko Tanaka"})
    out = gifts.intake()
    assert [g["escrows"] for g in out] == [2] and gifts.intake() == []
    gift = db.one("SELECT * FROM gifts WHERE tx_hash = %s", (tx_hash,))
    assert (gift["state"], gift["donor_name"], gift["zone_code"]) == ("distributed", "Aiko Tanaka", ZONE)
    assert gift["deposit_hash"].startswith("DEPOSIT") and gift["distributed"] == D("300.00")
    got = {r["household_id"]: r for r in rows(world)}
    # weights: 5 members -> factor 2.0, 1 member -> 1.0, same tier: two thirds and one third
    assert set(got) == {ids["big"], ids["one"]}
    assert (got[ids["big"]]["amount"], got[ids["one"]]["amount"]) == (D("200.00"), D("100.00"))
    assert all(r["state"] == "open" and r["tranche"] == gifts.OPEN_TRANCHE + gift["id"] for r in got.values())
    memo = ledger.created[0].memo
    assert (memo["l"], memo["p"], memo["g"], memo["z"], memo["att"]) == ("COMMUNITY", "solidarity", tx_hash, ZONE, "AB" * 32)
    assert ledger.loose == 0 and ledger.vault == 0


def test_a_gift_for_a_disaster_is_weighted_by_the_damage_tier_of_each_ward(world):
    world["ledger"].pay("450", {"d": world["disaster"]})
    gifts.intake()
    got = {r["household_id"]: r["amount"] for r in rows(world)}
    ids = world["ids"]
    # tier 3 x2.0, tier 2 x1.5: weights 4.0, 2.0 and 1.5
    assert got == {ids["big"]: D("240.00"), ids["one"]: D("120.00"), ids["other"]: D("90.00")}


def test_the_cap_holds_across_gifts_and_the_rest_waits_as_an_open_gift(world):
    ledger, ids = world["ledger"], world["ids"]
    ledger.pay("900", {"d": world["disaster"], "z": ZONE})
    gifts.intake()
    assert {r["household_id"]: r["amount"] for r in rows(world)} == {ids["big"]: D("400.00"), ids["one"]: D("400.00")}
    assert ledger.vault == D("100")
    ledger.pay("50", {"d": world["disaster"], "z": ZONE})
    gifts.intake()
    assert len(rows(world)) == 2 and ledger.vault == D("150")  # both households are at the cap


def test_an_open_gift_and_a_misaddressed_one_wait_for_the_next_disaster(world):
    ledger = world["ledger"]
    ledger.pay("120")
    ledger.pay("80", {"d": "TY-NEVER-HAPPENED", "z": ZONE})
    out = gifts.intake()
    assert all(g.get("open") for g in out) and rows(world) == []
    noted = db.query("SELECT note, disaster_id FROM gifts WHERE state = 'pooled' ORDER BY id DESC LIMIT 2")
    assert noted[0]["disaster_id"] is None and "open gift" in noted[0]["note"]
    assert ledger.vault == D("200")
    summary = gifts.distribute_open(world["disaster"])
    assert summary["created"] == 3 and summary["amount"] == D("199.99")  # rounded down, never up
    assert all("g" not in spec.memo for spec in ledger.created)
    assert gifts.distribute_open(world["disaster"])["created"] == 0 and len(ledger.created) == 3


def test_a_share_that_came_back_unclaimed_does_not_count_against_the_cap(world):
    ledger, ids = world["ledger"], world["ids"]
    ledger.pay("900", {"d": world["disaster"], "z": ZONE})
    gifts.intake()
    db.execute("UPDATE allocations SET state = 'expired' WHERE disaster_id = %s AND household_id = %s",
               (world["disaster"], ids["one"]))
    ledger.vault += D("400")  # the keeper cancelled the escrow and re-deposited it
    ledger.pay("100", {"d": world["disaster"], "z": ZONE})
    gifts.intake()
    assert [r["amount"] for r in rows(world, household_id=ids["one"], state="open")] == [D("100.00")]


def test_money_a_donor_adds_is_swept_into_the_pool_before_the_layer_ever_paid(world, monkeypatch):
    ledger = world["ledger"]
    ledger.loose = D("75")  # arrived with no gift memo scan yet, or on any layer account
    monkeypatch.setattr(keeper.pool, "loose_balance", lambda addr, issuer: ledger.loose if addr == world["address"] else D(0))
    out = keeper.reconcile()
    assert [o["owner"] for o in out] == [world["address"]] and ledger.vault == D("75") and ledger.loose == 0


def test_the_give_page_lists_each_gift_with_what_became_of_it(world, monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import main

    world["ledger"].pay("300", {"d": world["disaster"], "z": ZONE, "n": "Aiko <b>Tanaka</b>"})
    world["ledger"].pay("40")
    gifts.intake()
    monkeypatch.setenv("DEMO_MODE", "1")
    monkeypatch.setattr(main.keeper, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main.watch, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main, "_positions", lambda: [
        {"layer": "COMMUNITY", "address": world["address"], "available": D("40"), "loose": D(0), "locked": D("300")}])
    monkeypatch.setattr(main.xc, "ledger_time", lambda: 900_000_000)
    with TestClient(main.app) as client:
        page = client.get("/give").text
        assert f'value="{world["disaster"]}|{ZONE}"' in page and CALM not in page.split(world["disaster"], 1)[1][:400]
        frag = client.get("/frag/give").text
        assert "Aiko bTanakab" in frag and "<b>Tanaka" not in frag
        assert "2 escrows" in frag and "waits for the next disaster" in frag and world["address"] in frag
        donor = client.get("/frag/donor/COMMUNITY").text
        assert "Give, and see every gift" in donor and "Add funds" not in donor
