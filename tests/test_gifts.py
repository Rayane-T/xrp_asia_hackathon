"""Gifts from private people: the split, the audit of the community layer, the routes. No ledger."""
import copy
import hashlib
import importlib.util
import json
from decimal import Decimal as D
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from app.api import main
from app.disburse import gifts

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("audit", ROOT / "scripts" / "audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

RULES_BYTES = (ROOT / "rules.yaml").read_bytes()
RULES = yaml.safe_load(RULES_BYTES)
RH = hashlib.sha256(RULES_BYTES).hexdigest()
ADDR = {"issuer": "rISSUER", "oracle_committee": "rCOMMITTEE", "oracle_agents": ["rA", "rB", "rC"],
        "donors": {}, "community": "rCOMM"}
NOW = 1_000_000
ZONE = "JP-27-104"
OK = {"TransactionResult": "tesSUCCESS"}
WINDOW = RULES["community"]["window"]["demo_seconds"]


# ------------------------------------------------------------------ the split
def test_shares_follow_the_weights_and_never_pass_the_budget():
    out = gifts.shares(D(100), [(1, D(1), D(400)), (2, D(3), D(400))], D("0.5"))
    assert out == {1: D("25.00"), 2: D("75.00")}
    out = gifts.shares(D(100), [(i, D(1), D(400)) for i in range(3)], D("0.5"))
    assert set(out.values()) == {D("33.33")} and sum(out.values()) <= 100


def test_a_household_at_its_cap_leaves_its_part_to_the_others():
    out = gifts.shares(D(100), [(1, D(1), D(400)), (2, D(2), D(20)), (3, D(1), D(400))], D("0.5"))
    assert out == {1: D("40.00"), 2: D("20.00"), 3: D("40.00")}
    # everyone capped: the rest is not shared, it stays in the pool
    assert gifts.shares(D(10000), [(1, D(1), D(400)), (2, D(2), D(20))], D("0.5")) == {1: D("400.00"), 2: D("20.00")}
    assert gifts.shares(D(100), [(1, D(1), D(0)), (2, D(1), D(-5))], D("0.5")) == {}


def test_a_gift_too_small_to_split_creates_no_dust_escrow():
    assert gifts.shares(D(1), [(i, D(1), D(400)) for i in range(5)], D("0.5")) == {}


def test_the_name_shown_on_the_ledger_is_short_and_plain():
    assert gifts.clean_name("  Aiko <script>alert(1)</script> ") == "Aiko scriptalert1script"
    assert len(gifts.clean_name("x" * 200)) == gifts.MAX_NAME
    assert gifts.clean_name(None) == ""


# ------------------------------------------------------------------ the audit
def memo(payload):
    return [{"Memo": {"MemoType": b"relief/v1".hex().upper(),
                      "MemoData": json.dumps(payload).encode().hex().upper()}}]


ATT = {"hash": "ATT1", "TransactionType": "OracleSet", "Account": "rCOMMITTEE", "meta": OK,
       "Signers": [{"Signer": {"Account": s}} for s in ("rA", "rB")],
       "PriceDataSeries": [{"PriceData": {"BaseAsset": ZONE.encode().hex().upper().ljust(40, "0"),
                                          "AssetPrice": format(850, "x"), "Scale": 1}}],
       "Memos": memo({"d": "TY-1", "hz": "typhoon", "rules": RH, "ev": "00", "sim": 1})}


def gift(amount="300", d="TY-1", z=None, tx_hash="GIFT1"):
    payload = {"p": "gift", **({"d": d} if d else {}), **({"z": z} if z else {})}
    return {"hash": tx_hash, "TransactionType": "Payment", "Account": "rGIVER", "Destination": "rCOMM",
            "meta": {**OK, "delivered_amount": {"currency": "RLUSD", "issuer": "rISSUER", "value": amount}},
            "Memos": memo(payload)}


def escrow(sequence=10, amount="100", tier=3, g="GIFT1", h=None, zone=ZONE, tr=1001, window=WINDOW):
    return {"hash": f"ESC{sequence}", "TransactionType": "EscrowCreate", "Account": "rCOMM", "Sequence": sequence,
            "Amount": {"currency": "RLUSD", "issuer": "rISSUER", "value": amount}, "Destination": "rHOUSE",
            "Condition": "A0258020", "CancelAfter": NOW - 100 + window, "date": NOW - 100, "meta": OK,
            "Memos": memo({"d": "TY-1", "l": "COMMUNITY", "p": "solidarity", "z": zone, "t": tier, "att": "ATT1",
                           "h": h or f"h{sequence}", "tr": tr, **({"g": g} if g else {})})}


class FakeLedger:
    def __init__(self, community):
        self.community = community

    def transactions(self, account):
        return iter(self.community if account == "rCOMM" else [])

    def tx(self, tx_hash):
        return ATT if tx_hash == "ATT1" else None

    def close_time(self):
        return NOW


def run(community):
    return audit.audit(FakeLedger(community), RULES, RH, ADDR)


def checks(report):
    return sorted({f["check"] for f in report["findings"]})


def test_gift_shared_as_escrows_passes_and_is_accounted_for():
    finish = {"hash": "F", "TransactionType": "EscrowFinish", "Account": "rKEEPER", "Owner": "rCOMM",
              "OfferSequence": 10, "meta": OK}
    report = run([gift(), escrow(10), escrow(11), escrow(12), finish])
    assert report["findings"] == []
    layer = report["layers"]["COMMUNITY"]
    assert layer["gifts"] == {"count": 1, "amount": "300"}
    assert layer["by_state"]["released"] == {"count": 1, "amount": "100"}
    assert layer["by_state"]["locked"] == {"count": 2, "amount": "200"}


def test_money_returned_unclaimed_may_be_shared_again_as_an_open_gift():
    cancel = {"hash": "C", "TransactionType": "EscrowCancel", "Account": "rANY", "Owner": "rCOMM",
              "OfferSequence": 10, "meta": OK}
    again = escrow(20, amount="300", g=None, tr=1000, h="h10")
    assert run([gift(), escrow(10, amount="300"), cancel, again])["findings"] == []
    assert checks(run([gift(), escrow(10, amount="300"), again])) == ["G"]  # without the return: never given


def test_more_locked_than_was_given_is_caught():
    report = run([gift(amount="150"), escrow(10), escrow(11)])
    assert checks(report) == ["G"] and any("out of 150 given" in f["what"] for f in report["findings"])


def test_escrow_that_ignores_what_the_gift_was_for_is_caught():
    assert checks(run([gift(z="JP-27-107"), escrow(10)])) == ["G"]
    assert checks(run([gift(d="TY-OTHER"), escrow(10)])) == ["G"]
    assert checks(run([gift(), escrow(10, g="NOT-A-GIFT")])) == ["G"]


def test_household_above_the_cap_of_gifts_for_one_disaster_is_caught():
    report = run([gift(amount="900"), escrow(10, amount="300", h="same"),
                  escrow(11, amount="300", h="same", tr=1002, g=None)])
    assert checks(report) == ["G"] and "cap 400" in report["findings"][0]["what"]


def test_ward_the_disaster_did_not_pay_and_wrong_window_are_caught():
    assert checks(run([gift(), escrow(10, zone="JP-27-999")])) == ["G"]
    assert checks(run([gift(), escrow(10, window=WINDOW + 3600)])) == ["D"]
    assert checks(run([gift(), escrow(10, tier=1)])) == ["B"]


def test_community_money_leaving_by_another_road_is_caught():
    out = {"hash": "P", "TransactionType": "Payment", "Account": "rCOMM", "Destination": "rFRIEND",
           "meta": {**OK, "delivered_amount": {"currency": "RLUSD", "issuer": "rISSUER", "value": "50"}}}
    assert checks(run([gift(), out])) == ["E"]


def test_audit_without_a_community_account_reports_only_the_donors():
    addresses = {k: v for k, v in ADDR.items() if k != "community"}
    assert "COMMUNITY" not in audit.audit(FakeLedger([gift()]), RULES, RH, addresses)["layers"]
    rules = copy.deepcopy(RULES)
    del rules["community"]
    assert "COMMUNITY" not in audit.audit(FakeLedger([gift()]), rules, RH, ADDR)["layers"]


# ------------------------------------------------------------------ the routes
@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setattr(main.keeper, "run_forever", lambda *a, **k: None)
    monkeypatch.setattr(main.watch, "run_forever", lambda *a, **k: None)
    with TestClient(main.app, follow_redirects=False) as c:
        yield c


def test_giving_and_adding_funds_from_the_dashboard_exist_only_in_demo_mode(client, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "0")
    assert client.post("/give", data={"amount": "100"}).status_code == 404
    assert client.post("/donor/NGO/fund", data={"amount": "100"}).status_code == 404


def test_amounts_and_targets_are_validated_before_anything_is_sent(client, monkeypatch):
    monkeypatch.setenv("DEMO_MODE", "1")
    started = []
    monkeypatch.setattr(main, "_give_job", lambda *a: started.append(a))
    monkeypatch.setattr(main, "_fund_job", lambda *a: started.append(a))
    monkeypatch.setattr(main, "_paid_wards", lambda: [{"disaster_id": "TY-SIM-1796600000", "zone_code": ZONE}])
    for bad in ("0", "-5", "abc", "NaN", "1e9", "10.001", "Infinity", ""):
        assert client.post("/give", data={"amount": bad}).status_code == 422, bad
        assert client.post("/donor/NGO/fund", data={"amount": bad}).status_code == 422, bad
    assert client.post("/give", data={"amount": "50", "target": "x'; DROP TABLE gifts;--"}).status_code == 422
    assert client.post("/give", data={"amount": "50", "target": "TY-SIM-1796600000|JP-27-999"}).status_code == 422
    assert client.post("/give", data={"amount": "50", "target": "TY-SIM-1111111111"}).status_code == 422
    assert client.post("/donor/EVIL/fund", data={"amount": "50"}).status_code == 404
    assert client.post("/donor/COMMUNITY/fund", data={"amount": "50"}).status_code == 404  # gifts go through /give
    assert started == []
    assert client.post("/give", data={"amount": "50", "target": f"TY-SIM-1796600000|{ZONE}"}).status_code == 303
    assert client.post("/give", data={"amount": "50.50", "name": "Aiko"}).status_code == 303
    assert client.post("/donor/NGO/fund", data={"amount": "5000"}).status_code == 303
    for _ in range(50):
        if len(started) == 3:
            break
        __import__("time").sleep(0.02)
    assert sorted(a[0] for a in started if not isinstance(a[0], str)) == [D("50"), D("50.50")]
    assert ("NGO", D("5000")) in started
