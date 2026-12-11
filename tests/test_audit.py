"""The ledger-only audit, against a hand-built ledger: a clean history passes, each violation is caught."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("audit", ROOT / "scripts" / "audit.py")
audit = importlib.util.module_from_spec(spec)
spec.loader.exec_module(audit)

RULES_BYTES = (ROOT / "rules.yaml").read_bytes()
RULES = yaml.safe_load(RULES_BYTES)
RH = hashlib.sha256(RULES_BYTES).hexdigest()
ADDR = {"issuer": "rISSUER", "oracle_committee": "rCOMMITTEE", "oracle_agents": ["rA", "rB", "rC"],
        "donors": {"DonorNational": "rNAT", "DonorPrefecture": "rPREF", "DonorNGO": "rNGO"}}
NOW = 1_000_000
ZONE = "JP-27-104"
OK = {"TransactionResult": "tesSUCCESS"}


def memo(payload):
    return [{"Memo": {"MemoType": b"relief/v1".hex().upper(),
                      "MemoData": json.dumps(payload).encode().hex().upper()}}]


def attestation(score=85.0, signers=("rA", "rB"), rules=RH):
    return {"hash": "ATT1", "TransactionType": "OracleSet", "Account": "rCOMMITTEE", "meta": OK,
            "Signers": [{"Signer": {"Account": s}} for s in signers],
            "PriceDataSeries": [{"PriceData": {"BaseAsset": ZONE.encode().hex().upper().ljust(40, "0"),
                                               "AssetPrice": format(int(score * 10), "x"), "Scale": 1}}],
            "Memos": memo({"d": "TY-1", "hz": "typhoon", "rules": rules, "ev": "00", "sim": 1})}


def escrow(sequence=10, amount="1000", tier=3, att="ATT1", window=600, layer="NATIONAL", h=None, need=45):
    return {"hash": f"ESC{sequence}", "TransactionType": "EscrowCreate", "Account": "rNAT", "Sequence": sequence,
            "Amount": {"currency": "RLUSD", "issuer": "rISSUER", "value": amount}, "Destination": "rHOUSE",
            "Condition": "A0258020", "CancelAfter": NOW - 700 + window, "date": NOW - 700, "meta": OK,
            "Memos": memo({"d": "TY-1", "l": layer, "z": ZONE, "t": tier, "att": att, "h": h or f"h{sequence}",
                           **({} if need is None else {"n": need})})}


class FakeLedger:
    def __init__(self, national, att=None):
        self.by_account = {"rNAT": national}
        self.att = att or attestation()

    def transactions(self, account):
        return iter(self.by_account.get(account, []))

    def tx(self, tx_hash):
        return self.att if tx_hash == "ATT1" else None

    def close_time(self):
        return NOW


def run(national, att=None):
    return audit.audit(FakeLedger(national, att), RULES, RH, ADDR)


def checks(report):
    return sorted({f["check"] for f in report["findings"]})


def test_clean_history_passes_and_money_is_accounted_for():
    finish = {"hash": "F", "TransactionType": "EscrowFinish", "Account": "rHOUSE", "Owner": "rNAT",
              "OfferSequence": 10, "meta": OK}
    cancel = {"hash": "C", "TransactionType": "EscrowCancel", "Account": "rANY", "Owner": "rNAT",
              "OfferSequence": 11, "meta": OK}
    report = run([escrow(10), escrow(11, amount="500"), escrow(12, amount="250"), finish, cancel])
    assert report["findings"] == []
    states = report["layers"]["NATIONAL"]["by_state"]
    assert states["released"] == {"count": 1, "amount": "1000"}
    assert states["returned"] == {"count": 1, "amount": "500"}
    assert states["expired, not yet returned"] == {"count": 1, "amount": "250"}


def test_escrow_without_a_real_attestation_is_caught():
    assert checks(run([escrow(att="FAKE")])) == ["A"]


def test_attestation_signed_by_one_agent_or_an_outsider_is_caught():
    assert checks(run([escrow()], attestation(signers=("rA",)))) == ["A"]
    assert checks(run([escrow()], attestation(signers=("rA", "rINTRUDER")))) == ["A"]


def test_attestation_from_another_account_is_caught():
    att = attestation()
    att["Account"] = "rIMPOSTOR"
    assert checks(run([escrow()], att)) == ["A"]


def test_inflated_tier_is_caught():
    assert checks(run([escrow(tier=3)], attestation(score=45.0))) == ["B"]


def test_amount_above_the_cap_is_caught():
    assert checks(run([escrow(amount="2500")])) == ["C"]


def test_amount_above_what_the_tier_allows_is_caught():
    # tier 1 (score 45): 500 x 1.0 x 2.0 x 1.2 = 1200 at most, under the 2000 cap
    report = run([escrow(amount="1500", tier=1)], attestation(score=45.0))
    assert checks(report) == ["C"] and "more than the rules can give" in report["findings"][0]["what"]


def test_the_need_score_in_the_memo_bounds_the_amount():
    # Tier 1, need 45: factor 1.0, so 1200 at most. Need 62: factor 1.25, so 1500.
    low, high = attestation(score=45.0), attestation(score=45.0)
    assert run([escrow(amount="1200", tier=1, need=45)], low)["findings"] == []
    assert run([escrow(amount="1500", tier=1, need=62)], high)["findings"] == []
    assert checks(run([escrow(amount="1501", tier=1, need=62)], attestation(score=45.0))) == ["C"]
    # An escrow from before need scores existed carries none: it is held to the highest factor.
    assert run([escrow(amount="1500", tier=1, need=None)], attestation(score=45.0))["findings"] == []


def test_the_need_score_must_be_the_one_its_listed_conditions_give():
    def paid(need, conditions):
        e = escrow(amount="500", tier=1, need=need)
        e["Memos"] = memo({"d": "TY-1", "l": "NATIONAL", "z": ZONE, "t": 1, "att": "ATT1", "h": "h10",
                           "n": need, "nc": conditions})
        return run([e], attestation(score=45.0))
    # wheelchair +6 and no_car +3 on a base of 40: 49, and up to 59 with the baseline's own additions.
    assert paid(49, "no_car,wheelchair")["findings"] == [] and paid(59, "no_car,wheelchair")["findings"] == []
    assert paid(40, "")["findings"] == [] and paid(50, "")["findings"] == []
    for need, conditions in ((65, "no_car,wheelchair"), (48, "no_car,wheelchair"), (60, ""),
                             (49, "no_car,made_up"), (49, "no_car,no_car")):
        report = paid(need, conditions)
        assert checks(report) == ["C"], (need, conditions)
    assert "not what the rules give its conditions (49 to 59)" in paid(65, "no_car,wheelchair")["findings"][0]["what"]


def test_a_priority_layer_paying_below_its_need_floor_is_caught():
    ngo = copy.deepcopy(RULES)
    ngo["donors"]["NATIONAL"]["who"] = {"min_need": 55}
    assert audit.audit(FakeLedger([escrow(amount="500", need=58)]), ngo, RH, ADDR)["findings"] == []
    for need in (54, None):
        report = audit.audit(FakeLedger([escrow(amount="500", need=need)]), ngo, RH, ADDR)
        assert checks(report) == ["C"] and "this layer asks for 55" in report["findings"][0]["what"]


def test_many_escrows_adding_up_past_the_cap_are_caught():
    assert run([escrow(10, amount="1200"), escrow(11, amount="1200")])["findings"] == []   # two households: fine
    report = run([escrow(10, amount="1200", h="aa"), escrow(11, amount="1200", h="aa")])   # one household, twice
    whats = " ".join(f["what"] for f in report["findings"])
    assert "second escrow for the same household" in whats and "across overlapping grants" in whats


class TwoDisasters(FakeLedger):
    """ATT1 attests the typhoon TY-1 and ATT2 the flood FL-1 that follows it, both at tier 1 (score 45)."""

    def tx(self, tx_hash):
        if tx_hash == "ATT1":
            return attestation(score=45.0)
        if tx_hash == "ATT2":
            flood = attestation(score=45.0)
            flood["hash"] = "ATT2"
            flood["Memos"] = memo({"d": "FL-1", "hz": "flood", "rules": RH, "ev": "00", "sim": 1})
            return flood
        return None


def second_disaster(sequence, amount, h):
    e = escrow(sequence, amount=amount, tier=1, att="ATT2", h=h)
    e["Memos"] = memo({"d": "FL-1", "l": "NATIONAL", "z": ZONE, "t": 1, "att": "ATT2", "h": h})
    return e


def test_two_overlapping_disasters_are_not_two_payments():
    # Tier 1 gives one household 1200 at most (500 x 1.0 x 2.0 x 1.2). The typhoon paid 1000; the
    # flood that reaches the same household while that grant is running may add the difference.
    typhoon = escrow(10, amount="1000", tier=1, h="aa")
    honest = audit.audit(TwoDisasters([typhoon, second_disaster(11, "200", "aa")]), RULES, RH, ADDR)
    assert honest["findings"] == []
    # Paying the flood in full as well stays under the 2000 cap, and is still caught.
    twice = audit.audit(TwoDisasters([typhoon, second_disaster(11, "1000", "aa")]), RULES, RH, ADDR)
    assert checks(twice) == ["C"] and "a disaster was paid twice" in twice["findings"][0]["what"]
    # Another household is not concerned, and neither is a grant whose window has closed.
    assert audit.audit(TwoDisasters([typhoon, second_disaster(11, "1000", "bb")]), RULES, RH, ADDR)["findings"] == []
    later = second_disaster(11, "1000", "aa")
    later["date"], later["CancelAfter"] = typhoon["CancelAfter"] + 1, typhoon["CancelAfter"] + 601
    assert audit.audit(TwoDisasters([typhoon, later]), RULES, RH, ADDR)["findings"] == []


class StagedLedger(FakeLedger):
    """ATT1 is the first attestation (tier 2). Reviews follow it; `history` is what the committee
    account shows, so reviews that paid nothing are audited too."""

    def __init__(self, national, *reviews, first_score=65.0):
        first = attestation(score=first_score)
        first["date"] = NOW - 800
        super().__init__(national, first)
        self.reviews = {r["hash"]: r for r in reviews}
        self.by_account["rCOMMITTEE"] = [first, *reviews]

    def tx(self, tx_hash):
        return self.reviews.get(tx_hash) or super().tx(tx_hash)


def _revised(prev="ATT1", rev=2, score=85.0, out="top_up", at=NOW - 750, name="ATT2", ap=None):
    att = attestation(score=score)
    att["hash"], att["date"] = name, at
    att["Memos"] = memo({"d": "TY-1", "hz": "typhoon", "rules": RH, "ev": "00", "sim": 1, "rev": rev,
                         "prev": prev, "out": out, **({"ap": ap} if ap else {})})
    return att


def _topup(amount="1500", tr=2, att="ATT2"):
    e = escrow(11, amount=amount, tier=3, att=att, h="aa")
    e["Memos"] = memo({"d": "TY-1", "l": "NATIONAL", "z": ZONE, "t": 3, "att": att, "h": "aa", "tr": tr})
    return e


FIRST = dict(amount="500", tier=2, h="aa")


def staged(escrows, *reviews, **kw):
    return audit.audit(StagedLedger(escrows, *reviews, **kw), RULES, RH, ADDR)


def whats(report):
    return " | ".join(f["what"] for f in report["findings"])


def test_first_payment_then_top_up_after_ground_reports_passes():
    report = staged([escrow(10, **FIRST), _topup("1500")], _revised())
    assert report["findings"] == []
    assert [(a["revision"], a["outcome"]) for a in report["attestations"]] == [(1, ""), (2, "top_up")]


def test_top_up_beyond_the_revised_tier_or_on_a_broken_chain_is_caught():
    first = escrow(10, **FIRST)
    over = staged([first, _topup("1900")], _revised())   # 500 + 1900 > 2000
    assert "stages add up" in whats(over)
    orphan = staged([first, _topup("1500")], _revised(prev="NOPE"))
    assert "does not follow a valid earlier one" in whats(orphan)
    skipped = staged([first, _topup("1500")], _revised(rev=3))
    assert skipped["findings"]
    wrong_stage = staged([first, _topup("1500", tr=1)], _revised())
    assert "cites the attestation of stage 2" in whats(wrong_stage)


def test_a_chain_of_reviews_that_mostly_change_nothing_passes():
    quiet = _revised(score=65.0, out="no_change", at=NOW - 760, name="ATT2")
    later = _revised(prev="ATT2", rev=3, at=NOW - 720, name="ATT3")
    top = _topup("1500", tr=3, att="ATT3")
    report = staged([escrow(10, **FIRST), top], quiet, later)
    assert report["findings"] == []
    assert [a["outcome"] for a in report["attestations"]] == ["", "no_change", "top_up"]


def test_reviews_that_break_the_published_cycle_are_caught_even_if_they_paid_nothing():
    first = escrow(10, **FIRST)
    # ahead of the rhythm, the rules allow one thing only: the first review of a typhoon raising a tier
    assert "sooner than the published rhythm" not in whats(staged([first], _revised(at=NOW - 795)))
    assert "sooner than the published rhythm" in whats(staged([first], _revised(at=NOW - 795, score=65.0, out="no_change")))
    second = staged([first], _revised(at=NOW - 780, score=65.0, out="no_change"),
                    _revised(prev="ATT2", rev=3, at=NOW - 775, name="ATT3"))
    assert "sooner than the published rhythm" in whats(second)
    assert "after the disaster's closing date" in whats(staged([first], _revised(at=NOW + 4000)))
    assert "says no change but raises a tier" in whats(staged([first], _revised(out="no_change")))
    assert "says top up but raises no tier" in whats(staged([first], _revised(score=65.0)))
    assert "lowers or drops a score" in whats(staged([first], _revised(score=50.0, out="no_change")))
    fork = staged([first], _revised(), _revised(name="ATT2B"))
    assert "two reviews follow the same attestation" in whats(fork)
    many = _revised(rev=RULES["oracle"]["review"]["max_reviews"] + 2)
    assert staged([first], many)["findings"]
    stray = {"hash": "P", "TransactionType": "Payment", "Account": "rCOMMITTEE", "meta": OK}
    ledger = StagedLedger([first])
    ledger.by_account["rCOMMITTEE"].append(stray)
    assert "committee account sent a Payment" in whats(audit.audit(ledger, RULES, RH, ADDR))


def test_top_up_in_a_zone_the_review_did_not_raise_is_caught():
    quiet = _revised(score=65.0, out="no_change")
    e = _topup("100")
    e["Memos"] = memo({"d": "TY-1", "l": "NATIONAL", "z": ZONE, "t": 2, "att": "ATT2", "h": "aa", "tr": 2})
    assert "a zone whose tier this review did not raise" in whats(staged([escrow(10, **FIRST), e], quiet))


COUNCIL = {"National": "rNAT", "Prefecture": "rPREF", "NGO": "rNGO", "Municipality": "rTOWN", "Coordinator": "rPROG"}
ADDR_C = dict(ADDR, hold_council="rCOUNCIL", council_members=COUNCIL)


def council_decision(outcome="approve", signers=("rNAT", "rNGO", "rTOWN"), rev=2, disaster="TY-1", name="DEC1",
                     kind="AccountSet", account="rCOUNCIL"):
    return {"hash": name, "TransactionType": kind, "Account": account, "meta": OK, "date": NOW - 770,
            "Signers": [{"Signer": {"Account": s}} for s in signers],
            "Memos": memo({"d": disaster, "rev": rev, "dg": "ab" * 32, "co": outcome, "tr": "cd" * 32})}


def held_then(decision, cites="DEC1", score=85.0):
    """A first attestation at tier 1, then a review that climbs two tiers citing a council decision."""
    ledger = StagedLedger([escrow(10, amount="500", tier=1, h="aa")],
                          _revised(score=score, ap={"tx": cites} if cites else None), first_score=45.0)
    ledger.by_account["rCOUNCIL"] = [decision] if decision else []
    return audit.audit(ledger, RULES, RH, ADDR_C)


def test_a_jump_of_two_tiers_needs_a_council_decision_signed_by_three_members():
    assert "without a council decision to approve in full" in whats(held_then(None, cites=None))
    clean = held_then(council_decision())
    assert clean["findings"] == []
    assert clean["attestations"][-1]["approved_by_council"] and clean["attestations"][-1]["council_decision"] == "DEC1"
    assert clean["council_decisions"][0]["signers"] == ["Municipality", "NGO", "National"]
    # Two members, or three signatures of which one is a stranger's: the audit counts members only.
    assert "signed by 2 council members" in whats(held_then(council_decision(signers=("rNAT", "rNGO"))))
    assert "signed by 2 council members" in whats(held_then(council_decision(signers=("rNAT", "rNGO", "rSTRANGER"))))
    assert "signed by 1 council members" in whats(held_then(council_decision(signers=("rNAT", "rNAT", "rNAT"))))


def test_a_review_cannot_cite_a_decision_that_is_not_the_councils_or_not_for_it():
    assert "not a transaction of the hold council account" in whats(held_then(council_decision(), cites="NOPE"))
    assert "not a transaction of the hold council account" in whats(
        held_then(council_decision(account="rSOMEONE")))             # same memo, another account
    assert "another disaster or another review" in whats(held_then(council_decision(rev=3)))
    assert "another disaster or another review" in whats(held_then(council_decision(disaster="TY-2")))
    assert "set the reports aside" in whats(held_then(council_decision(outcome="set_aside")))


def test_a_partial_decision_covers_one_tier_and_not_two():
    assert "the council allowed one tier" in whats(held_then(council_decision(outcome="partial")))
    assert held_then(council_decision(outcome="partial"), score=79.9)["findings"] == []


def test_the_council_account_does_nothing_but_decide():
    report = held_then(council_decision(kind="Payment", name="PAY"), cites=None)
    assert "hold council account sent a Payment" in whats(report)


def test_zone_outside_the_layer_area_is_caught():
    outside = escrow(layer="PREFECTURE", amount="200")
    outside["Account"] = "rPREF"
    ledger = FakeLedger([])
    ledger.by_account = {"rPREF": [outside]}
    att = attestation()
    att["PriceDataSeries"][0]["PriceData"]["BaseAsset"] = "JP-13-108".encode().hex().upper().ljust(40, "0")
    ledger.att = att
    outside["Memos"] = memo({"d": "TY-1", "l": "PREFECTURE", "z": "JP-13-108", "t": 3, "att": "ATT1", "h": "aa"})
    outside["CancelAfter"] = outside["date"] + 420
    report = audit.audit(ledger, RULES, RH, ADDR)
    assert checks(report) == ["C"] and "outside the layer's area" in report["findings"][0]["what"]


def test_other_ways_out_of_a_donor_account_are_caught():
    offer = {"hash": "O", "TransactionType": "OfferCreate", "Account": "rNAT", "meta": OK}
    swap = {"hash": "X", "TransactionType": "Payment", "Account": "rNAT", "Destination": "rFRIEND", "meta": dict(
        OK, delivered_amount="5000000"), "SendMax": {"currency": "RLUSD", "issuer": "rISSUER", "value": "900"}}
    other_vault = {"hash": "V", "TransactionType": "VaultDeposit", "Account": "rNAT", "VaultID": "BAD", "meta": OK}
    own_vault = dict(other_vault, hash="V2", VaultID="POOL")
    addr = dict(ADDR, vault_id="POOL")
    report = audit.audit(FakeLedger([escrow(), offer, swap, other_vault, own_vault]), RULES, RH, addr)
    assert sorted(f["where"] for f in report["findings"]) == ["O", "V", "X"]


def test_stretched_expiry_and_missing_condition_are_caught():
    assert checks(run([escrow(window=3600)])) == ["D"]
    bare = escrow()
    del bare["Condition"]
    assert checks(run([bare])) == ["D"]


def test_direct_payment_out_of_a_donor_account_is_caught():
    leak = {"hash": "P", "TransactionType": "Payment", "Account": "rNAT", "Destination": "rFRIEND",
            "meta": dict(OK, delivered_amount={"currency": "RLUSD", "issuer": "rISSUER", "value": "900"})}
    assert checks(run([escrow(), leak])) == ["E"]


def test_other_rules_version_is_reported():
    assert checks(run([escrow()], attestation(rules="0" * 64))) == ["R"]


def test_failed_transactions_are_ignored():
    failed = copy.deepcopy(escrow(99, amount="999999"))
    failed["meta"] = {"TransactionResult": "tecNO_PERMISSION"}
    assert run([escrow(), failed])["findings"] == []
